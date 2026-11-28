"""Unit tests for SQLite FTS5 + vector hybrid knowledge search and consolidation."""

from pathlib import Path

import pytest

from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter, sanitize_fts5_query
from app.application.knowledge_service import KnowledgeService
from app.bootstrap.config import load_config


def test_sanitize_fts5_query_handles_compiler_punctuation():
    raw = 'src/main.c:42:10: fatal error: "openssl/ssl.h": cannot find -lssl'
    sanitized = sanitize_fts5_query(raw)
    assert '"src/main.c"' in sanitized
    assert '"openssl/ssl.h"' in sanitized
    assert '"-lssl"' in sanitized


@pytest.mark.asyncio
async def test_hybrid_knowledge_search_rrf_and_consolidation(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(
        db_path=tmp_path / "wm.db",
        embedding_dimensions=cfg.memory.embedding_dimensions,
    )
    await storage.initialize()
    service = KnowledgeService(config=cfg, storage=storage)

    await service.record_note(
        domain="packages",
        target="curl",
        issue="configure: error: openssl libraries not found (-lssl)",
        resolution="Add openssl to build.dependencies in package.manifest",
    )
    await service.record_note(
        domain="packages",
        target="zlib",
        issue="missing -fPIC in static archive build on musl",
        resolution="Set CFLAGS='-O2 -fPIC' under [build.environment]",
    )

    hits = await service.search(
        'error: cannot find -lssl in configure', domain="packages"
    )
    assert len(hits) >= 1
    assert hits[0].target == "curl"

    # Trigger automatic consolidation at consolidate_threshold (5)
    for i in range(5):
        await service.record_note(
            domain="packages",
            target="busybox",
            issue=f"musl header issue #{i}",
            resolution=f"patch step #{i}",
        )

    entries = await storage.list_knowledge(domain="packages", target="busybox")
    assert len(entries) == 1
    assert entries[0].capture_type == "consolidated"
    assert "musl header issue #0" in entries[0].issue
    assert "patch step #4" in entries[0].resolution


@pytest.mark.asyncio
async def test_prime_context_surfaces_cross_target_lessons_with_target_boost(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(
        db_path=tmp_path / "wm.db",
        embedding_dimensions=cfg.memory.embedding_dimensions,
    )
    await storage.initialize()
    service = KnowledgeService(config=cfg, storage=storage)

    await service.record_note(
        domain="packages",
        target="elfutils",
        issue="musl missing error.h header during configure",
        resolution="Use argp-standalone or patch error() calls on musl",
    )
    await service.record_note(
        domain="packages",
        target="busybox",
        issue="musl missing error.h header during build",
        resolution="Disable FEATURE_ERROR_H in busybox config",
    )

    # Cross-target priming for a third package still finds the musl lesson
    primed_cross = await service.prime_context(
        domain="packages",
        target="diffutils",
        query="musl missing error.h header",
    )
    assert "elfutils" in primed_cross or "busybox" in primed_cross

    # Exact target match ranks first when target matches
    hits = await service.search(
        "musl missing error.h header",
        domain="packages",
        target=None,
        target_boost="busybox",
    )
    assert hits[0].target == "busybox"


@pytest.mark.asyncio
async def test_consolidation_keeps_newest_first_and_caps_size(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(
        db_path=tmp_path / "wm.db",
        embedding_dimensions=cfg.memory.embedding_dimensions,
    )
    await storage.initialize()
    service = KnowledgeService(config=cfg, storage=storage)

    for i in range(5):
        await service.record_note(
            domain="packages",
            target="zlib",
            issue=f"issue #{i} " + ("x" * 250),
            resolution=f"resolution #{i} " + ("y" * 250),
        )

    entries = await storage.list_knowledge(domain="packages", target="zlib")
    assert len(entries) == 1
    assert entries[0].capture_type == "consolidated"
    assert len(entries[0].issue) <= 1200
    assert len(entries[0].resolution) <= 1200
    assert "issue #4" in entries[0].issue
    assert "resolution #4" in entries[0].resolution

    with pytest.raises(ValueError, match="trivial"):
        await service.record_note(
            domain="packages",
            target="zlib",
            issue="Completed packages: zlib",
            resolution="LGTM",
            capture_type="automatic",
        )


