"""Unit and integration tests for parameterized session templates."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from blacksheep.contents import FormContent, JSONContent
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage


def test_load_session_templates_and_multi_variable_rendering(tmp_path: Path) -> None:
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    override = tmp_path / ".wintermute" / "config.toml"
    override.write_text(
        """
[sessions.templates.auto_extracted]
prompt = "Audit {repo_name} for {category} issues in {scope}"
domain = "straylight"

[sessions.templates.with_defaults]
title = "Build {pkg_name} ({arch})"
prompt = "Build {pkg_name} for {arch} with flags {flags}"
domain = "packages"

[sessions.templates.with_defaults.args.arch]
default = "x86_64"

[sessions.templates.with_defaults.args.flags]
default = "none"
required = false
""".lstrip(),
        encoding="utf-8",
    )

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    assert "upgrade_package_group" in cfg.session_templates
    upg = cfg.session_templates["upgrade_package_group"]
    assert [a.name for a in upg.args] == ["package_group"]
    assert upg.render_prompt({"package_group": "base"}) == "Upgrade all packages on group base"

    auto = cfg.session_templates["auto_extracted"]
    assert [a.name for a in auto.args] == ["repo_name", "category", "scope"]
    assert (
        auto.render_prompt({"repo_name": "straylight", "category": "security", "scope": "daemon"})
        == "Audit straylight for security issues in daemon"
    )
    with pytest.raises(ValueError, match="category"):
        auto.render_prompt({"repo_name": "straylight", "scope": "daemon"})

    with_def = cfg.session_templates["with_defaults"]
    assert with_def.render_prompt({"pkg_name": "zlib"}) == "Build zlib for x86_64 with flags none"
    assert (
        with_def.render_optional(with_def.title, {"pkg_name": "zlib"})
        == "Build zlib (x86_64)"
    )


@pytest.mark.asyncio
async def test_web_session_templates_api_and_ui(tmp_path: Path) -> None:
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@f.local"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=docs_dir, check=True, capture_output=True)
    (docs_dir / "README.md").write_text("# Init\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=docs_dir, check=True, capture_output=True)

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="ok",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf_r = await client.get("/health")
        csrf_val = csrf_r.cookies["wintermute_csrf"].value
        csrf_hdr = {"X-CSRF-Token": csrf_val, "Cookie": f"wintermute_csrf={csrf_val}"}

        # 1. List templates endpoint
        tpl_r = await client.get("/api/session-templates")
        assert tpl_r.status == 200
        tpls = (await tpl_r.json())["templates"]
        names = {t["name"] for t in tpls}
        assert {"upgrade_package_group", "patch_cve"} <= names

        # 2. Sessions HTML includes template selector, JSON payload, and #ns-title above #ns-prompt
        page_r = await client.get("/sessions")
        assert page_r.status == 200
        page_html = await page_r.text()
        assert 'id="ns-session-template"' in page_html
        assert 'name="session_template"' in page_html
        assert 'id="wm-session-templates"' in page_html
        assert "upgrade_package_group" in page_html
        assert page_html.index('id="ns-title"') < page_html.index('id="ns-prompt"')
        assert page_html.index('id="ns-title"') < page_html.index('<details class="wm-disclosure">')

        # 3. Create session via JSON template_args (multi-variable)
        create_r = await client.post(
            "/api/sessions",
            content=JSONContent(
                {
                    "session_template": "patch_cve",
                    "template_args": {
                        "cve_id": "CVE-2026-9999",
                        "package_name": "curl",
                    },
                }
            ),
            headers=csrf_hdr,
        )
        assert create_r.status == 201
        sess = (await create_r.json())["session"]
        assert sess["prompt"] == "Investigate and patch CVE-2026-9999 in package curl (notes: none)"
        assert sess["title"] == "Patch CVE-2026-9999 in curl"
        assert sess["domain"] == "packages"

        # 4. Create session via HTML form arg_<name> fields
        form_r = await client.post(
            "/api/sessions",
            content=FormContent(
                [
                    ("_csrf", csrf_val),
                    ("session_template", "upgrade_package_group"),
                    ("arg_package_group", "base"),
                ]
            ),
            headers=csrf_hdr,
        )
        assert form_r.status == 201
        sess2 = (await form_r.json())["session"]
        assert sess2["prompt"] == "Upgrade all packages on group base"
        assert sess2["title"] == "Upgrade package group (base)"

        # 5. Missing required arg -> 400
        bad_r = await client.post(
            "/api/sessions",
            content=JSONContent({"session_template": "upgrade_package_group", "template_args": {}}),
            headers=csrf_hdr,
        )
        assert bad_r.status == 400
        assert "package_group" in (await bad_r.json())["error"]
    finally:
        await app.stop()
