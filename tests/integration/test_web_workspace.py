"""Integration tests for the Workspace view, git/package inspection, and direct `rig` runner."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest
from blacksheep.contents import FormContent, JSONContent
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {
        "recipes": {},
        "modules": {
            "pkg": {
                "recipes": {
                    "build": {
                        "name": "build",
                        "doc": "Compile a user-space package",
                        "parameters": [{"name": "pkg_name", "kind": "singular"}],
                    },
                    "build-group": {
                        "name": "build-group",
                        "doc": "Compile all packages in a group",
                        "parameters": [{"name": "group_name", "kind": "singular"}],
                    },
                }
            },
            "git": {
                "recipes": {
                    "status": {
                        "name": "status",
                        "doc": "List git status of all repositories",
                        "parameters": [],
                    },
                }
            },
        },
    }


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@freeside.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def _seed_workspace(tmp_path: Path) -> None:
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".gitignore").write_text(".wintermute/\nbuild/\npackages/\n", encoding="utf-8")
    (tmp_path / "freeside.toml").write_text(
        '[workspace]\norg = "freeside-os"\n\n[repos.packages]\npath = "packages"\nkind = "packages"\n',
        encoding="utf-8",
    )
    _init_git_repo(tmp_path)
    subprocess.run(["git", "add", ".gitignore", "freeside.toml"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "gitignore"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    pkg_repo = tmp_path / "packages"
    _init_git_repo(pkg_repo)
    # Leave an untracked file in packages repo so it shows as dirty
    (pkg_repo / "UNTRACKED.txt").write_text("dirty\n", encoding="utf-8")

    # Seed package manifests
    for name, version, group, desc in [
        ("zlib", "1.4", "base", "Compression library"),
        ("bash", "5.3", "base", "GNU Bourne-Again SHell"),
        ("curl", "8.8.0", "net", "URL transfer tool"),
    ]:
        pdir = pkg_repo / name
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "package.manifest").write_text(
            f'[package]\nname = "{name}"\nversion = "{version}"\ngroup = "{group}"\ndescription = "{desc}"\n',
            encoding="utf-8",
        )

    out_dir = tmp_path / "build" / "packages"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "zlib-1.4-1.tar.gz").write_bytes(b"zlib-tar")
    (out_dir / "bash-5.2-1.tar.gz").write_bytes(b"bash-old-tar")


async def _csrf_header(client: TestClient) -> dict[str, str]:
    r = await client.get("/health")
    val = r.cookies["wintermute_csrf"].value
    return {"X-CSRF-Token": val, "Cookie": f"wintermute_csrf={val}"}


@pytest.mark.asyncio
async def test_workspace_view_repos_packages_and_direct_just(
    tmp_path: Path,
) -> None:
    _seed_workspace(tmp_path)

    recorded_cmds: list[list[str]] = []
    release_slow = asyncio.Event()

    async def _fake_runner(
        cmd: list[str], _cwd: Path, _env: dict[str, str]
    ) -> tuple[int, str, str]:
        recorded_cmds.append(list(cmd))
        if "pkg" in cmd and "build" in cmd and "curl" in cmd:
            await release_slow.wait()
        return 0, f"ran {' '.join(cmd[1:])}\n", ""

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(
        config=cfg,
        dump_provider=_fake_dump,
        command_runner=_fake_runner,
    )
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf = await _csrf_header(client)

        # 0. Landing page at / and brand link / visual identity assets
        home = await client.get("/")
        assert home.status == 200
        home_html = await home.text()
        assert "Wintermute Mission Control" in home_html
        assert 'class="wm-brand" href="/"' in home_html
        assert 'theme-color" content="#090c14"' in home_html
        assert "favicon.svg" in home_html
        assert "logo.svg" in home_html
        assert "JetBrains+Mono" in home_html
        assert "CLI &amp; Shortcuts" in home_html

        assert (await client.get("/static/assets/logo.svg")).status == 200
        assert (await client.get("/static/assets/favicon.svg")).status == 200

        # 1. HTML page renders and puts Workspace above Sessions in nav
        page = await client.get("/workspace")
        assert page.status == 200
        html = await page.text()
        nav_html = html[html.index('<nav aria-label="Main navigation">') :]
        assert nav_html.index('href="/workspace"') < nav_html.index('href="/sessions"')
        assert html.index('id="workspace-jobs"') < html.index('id="workspace-job-detail"')
        assert html.index("Repositories") < html.index("Open PRs") < html.index("Rig runner")
        assert "Rig targets" in html
        assert "rig build --pkg-group linux" in html
        assert 'id="workspace-packages"' not in html
        assert "pkg::build-group" in html

        # 2. Git repo statuses
        repos_r = await client.get("/api/workspace/repos")
        assert repos_r.status == 200
        repos = (await repos_r.json())["repos"]
        by_rel = {r["rel_path"]: r for r in repos}
        assert by_rel["."]["dirty"] is False
        assert by_rel["."]["branch"] == "main"
        assert by_rel["packages"]["dirty"] is True
        assert by_rel["packages"]["untracked_count"] == 4

        # 3. Packages & build state + filtering
        pkgs_r = await client.get("/api/workspace/packages")
        assert pkgs_r.status == 200
        pkgs_data = await pkgs_r.json()
        assert pkgs_data["summary"] == {"total": 3, "built": 1, "outdated": 1, "not_built": 1}
        by_name = {p["name"]: p for p in pkgs_data["packages"]}
        assert by_name["zlib"]["build_status"] == "built"
        assert by_name["zlib"]["up_to_date"] is True
        assert by_name["zlib"]["modified_at"]
        assert by_name["bash"]["build_status"] == "outdated"
        assert by_name["bash"]["built_version"] == "5.2"
        assert by_name["bash"]["manifest_version"] == "5.3"
        assert by_name["curl"]["build_status"] == "not_built"

        outdated_r = await client.get("/api/workspace/packages?status=outdated")
        outdated = (await outdated_r.json())["packages"]
        assert [p["name"] for p in outdated] == ["bash"]

        # 4. Direct rig target execution (no LLM)
        run_r = await client.post(
            "/api/workspace/rig/run",
            content=JSONContent({"recipe": "pkg::build-group", "params": {"group_name": "linux"}}),
            headers=csrf,
        )
        assert run_r.status == 202
        job = (await run_r.json())["job"]
        await asyncio.sleep(0.05)

        job_r = await client.get(f"/api/workspace/rig/jobs/{job['id']}")
        assert job_r.status == 200
        finished = (await job_r.json())["job"]
        assert finished["status"] == "completed"
        assert finished["exit_code"] == 0
        assert "pkg build-group linux" in finished["output"]
        assert any(cmd[-3:] == ["pkg", "build-group", "linux"] for cmd in recorded_cmds)

        # Validation errors
        bad_r = await client.post(
            "/api/workspace/rig/run",
            content=JSONContent({"recipe": "pkg::build-group", "params": {}}),
            headers=csrf,
        )
        assert bad_r.status == 400

        missing_r = await client.post(
            "/api/workspace/rig/run",
            content=JSONContent({"recipe": "nonexistent::target"}),
            headers=csrf,
        )
        assert missing_r.status == 404

        # HTMX form submission & cancellation
        htmx_headers = {**csrf, "HX-Request": "true"}
        slow_r = await client.post(
            "/api/workspace/rig/run",
            content=FormContent({"recipe": "pkg::build", "param_pkg_name": "curl"}),
            headers=htmx_headers,
        )
        assert slow_r.status == 200
        assert slow_r.headers.get_first(b"hx-trigger") == b"wm:workspace-jobs-refresh"
        slow_html = await slow_r.text()
        assert "pkg::build curl" in slow_html

        jobs_partial = await client.get("/api/workspace/rig/jobs?partial=1", headers=htmx_headers)
        assert jobs_partial.status == 200
        assert "every 2s[!document.hidden]" in (await jobs_partial.text())

        shell_r = await client.get("/ui/shell")
        assert shell_r.status == 200
        shell_html = await shell_r.text()
        assert "pkg::build curl" in shell_html
        assert "rig runner" in shell_html

        jobs_list = (await (await client.get("/api/workspace/rig/jobs")).json())["jobs"]
        # Backwards-compatible /api/workspace/just/jobs alias still works
        legacy_jobs_r = await client.get("/api/workspace/just/jobs")
        assert legacy_jobs_r.status == 200
        assert len((await legacy_jobs_r.json())["jobs"]) == len(jobs_list)

        running_id = next(j["id"] for j in jobs_list if j["recipe"] == "pkg::build")
        cancel_r = await client.post(
            f"/api/workspace/rig/jobs/{running_id}/cancel",
            headers=csrf,
        )
        assert cancel_r.status == 200
        assert (await cancel_r.json())["job"]["status"] == "cancelled"

        done_partial = await client.get(
            f"/api/workspace/rig/jobs/{running_id}?partial=1",
            headers=htmx_headers,
        )
        assert done_partial.status == 200
        assert done_partial.headers.get_first(b"hx-trigger") == b"wm:workspace-jobs-refresh"
        release_slow.set()

        # 5. Open PRs endpoint & workspace tab render open PRs across GitHub repos
        ws_page_html = await (await client.get("/workspace")).text()
        assert "/api/workspace/prs?partial=1" in ws_page_html
        assert "Open PRs" in ws_page_html

        async def _fake_get_open_prs(**_kwargs: Any) -> dict[str, Any]:
            return {
                "pull_requests": [
                    {
                        "repo": "packages",
                        "github_repo": "freeside-os/packages",
                        "number": 21,
                        "title": "bash: upgrade to 5.3",
                        "url": "https://github.com/freeside-os/packages/pull/21",
                        "head": "wintermute/session_xyz",
                        "base": "main",
                        "author": "dq",
                        "draft": False,
                        "created_at": "2026-11-30T01:00:00Z",
                        "updated_at": "2026-11-30T01:05:00Z",
                    }
                ],
                "errors": [],
                "repos_checked": ["packages"],
                "token_configured": True,
            }

        container.workspace_service.get_open_pull_requests = _fake_get_open_prs  # type: ignore[method-assign]
        prs_json = await (await client.get("/api/workspace/prs")).json()
        assert len(prs_json["pull_requests"]) == 1
        assert prs_json["pull_requests"][0]["number"] == 21

        prs_partial = await client.get("/api/workspace/prs?partial=1", headers=htmx_headers)
        assert prs_partial.status == 200
        prs_html = await prs_partial.text()
        assert "https://github.com/freeside-os/packages/pull/21" in prs_html
        assert "bash: upgrade to 5.3" in prs_html
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_workspace_rig_schema_option_and_flag_params(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)

    rig_schema = {
        "version": 1,
        "workspace_root": str(tmp_path),
        "repos": {"packages": {"kind": "packages"}},
        "commands": [
            {
                "id": "build",
                "tool_name": "rig_build",
                "cli_args": ["build"],
                "description": "Build any target",
                "parameters": [
                    {"name": "target", "kind": "argument", "type": "string", "required": False, "default": None},
                    {"name": "pkg_name", "kind": "option", "opts": ["--pkg"], "type": "string", "required": False, "default": None},
                    {"name": "pkg_group", "kind": "option", "opts": ["--pkg-group"], "type": "string", "required": False, "default": None},
                    {"name": "outdated", "kind": "option", "opts": ["--outdated"], "type": "boolean", "required": False, "default": False},
                ],
                "read_only": False,
                "affected_repos": ["packages"],
                "lock_scope": "pkg",
                "agent_allowed": True,
            },
            {
                "id": "utils pkg verify",
                "tool_name": "rig_utils_pkg_verify",
                "cli_args": ["utils", "pkg", "verify"],
                "description": "Verify packages",
                "parameters": [
                    {"name": "pkg_name", "kind": "argument", "type": "string", "required": False, "default": None},
                    {"name": "verify_all", "kind": "option", "opts": ["--all"], "type": "boolean", "required": False, "default": False},
                ],
                "read_only": True,
                "affected_repos": ["packages"],
                "lock_scope": None,
                "agent_allowed": True,
            },
        ],
    }

    recorded_cmds: list[list[str]] = []

    async def _fake_runner(
        cmd: list[str], _cwd: Path, _env: dict[str, str]
    ) -> tuple[int, str, str]:
        recorded_cmds.append(list(cmd))
        return 0, "ok\n", ""

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(
        config=cfg,
        dump_provider=lambda _ws: rig_schema,
        command_runner=_fake_runner,
    )
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf = await _csrf_header(client)

        recipes_r = await client.get("/api/workspace/rig/recipes")
        assert recipes_r.status == 200
        recipes = (await recipes_r.json())["recipes"]
        by_name = {r["name"]: r for r in recipes}
        assert by_name["build"]["parameters"][1]["flag"] == "--pkg"
        assert by_name["utils pkg verify"]["parameters"][1]["param_type"] == "boolean"

        r1 = await client.post(
            "/api/workspace/rig/run",
            content=JSONContent({"recipe": "build", "params": {"pkg_name": "zlib"}}),
            headers=csrf,
        )
        assert r1.status == 202

        r2 = await client.post(
            "/api/workspace/rig/run",
            content=JSONContent({"recipe": "build", "params": {"outdated": "true"}}),
            headers=csrf,
        )
        assert r2.status == 202

        r3 = await client.post(
            "/api/workspace/rig/run",
            content=JSONContent({"recipe": "utils pkg verify", "params": {"verify_all": "true"}}),
            headers=csrf,
        )
        assert r3.status == 202
        await asyncio.sleep(0.05)

        assert any(cmd[-3:] == ["build", "--pkg", "zlib"] for cmd in recorded_cmds)
        assert any(cmd[-2:] == ["build", "--outdated"] for cmd in recorded_cmds)
        assert any(cmd[-4:] == ["utils", "pkg", "verify", "--all"] for cmd in recorded_cmds)
    finally:
        await app.stop()
