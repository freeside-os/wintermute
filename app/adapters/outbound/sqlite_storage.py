"""Unified SQLite persistence and hybrid FTS5 + vector knowledge base adapter."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

import aiosqlite
from opentelemetry import trace

from app.application.ports import StoragePort
from app.domain.cost import (
    DEFAULT_BILLING_TIMEZONE,
    CostLedgerEntry,
    ModelPricing,
    TokenUsage,
    billing_day_and_month,
    compute_deterministic_embedding,
    current_billing_day,
    current_billing_month,
)
from app.domain.models import (
    AgentRole,
    Attachment,
    KnowledgeEntry,
    QueuedFollowup,
    SessionPullRequest,
    SubagentRun,
    Task,
    TaskEvent,
    TaskMessage,
    TaskStatus,
    WorkUnit,
    WorkUnitAttempt,
    WorkUnitStatus,
    new_id,
    utcnow_iso,
)
from app.domain.package_watch import (
    CveScanRun,
    CveStatus,
    PackageCheckStatus,
    PackageCveRecord,
    PackageUpdateRecord,
    PackageWatchRun,
)
from app.domain.session_state_machine import (
    normalize_session_status,
    validate_session_transition,
)
from app.domain.work_unit_state_machine import (
    normalize_work_unit_status,
    validate_work_unit_transition,
)

_T = TypeVar("_T")

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")


def sanitize_fts5_query(query: str) -> str:
    """Convert raw compiler/error text into a safe FTS5 OR MATCH query."""
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in _FTS_TOKEN_RE.findall(query):
        # Split paths/colons as sub-tokens too while preserving exact flag/file tokens
        cleaned = raw.strip('":()[]{}')
        if len(cleaned) < 2:
            continue
        for candidate in [cleaned, cleaned.split(":", 1)[0], *re.split(r"[:/]", cleaned)]:
            c = candidate.strip()
            if len(c) >= 2 and c not in seen:
                seen.add(c)
                escaped = c.replace('"', '""')
                tokens.append(f'"{escaped}"')
    if not tokens:
        return ""
    return " OR ".join(tokens[:_FTS_MAX_TOKENS])


_FTS_MAX_TOKENS = 24
_SQLITE_CONNECT_TIMEOUT_S = 15.0
_SQLITE_BUSY_TIMEOUT_MS = 10000
_SQLITE_LOCK_MAX_RETRIES = 5
_SQLITE_LOCK_BACKOFF_S = 0.05


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


@dataclass(slots=True)
class SQLiteStorageAdapter(StoragePort):
    db_path: Path
    embedding_dimensions: int = 768
    billing_timezone: str = DEFAULT_BILLING_TIMEZONE
    on_event_persisted: Callable[[int, TaskEvent], None] | None = None
    _write_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(str(self.db_path), timeout=_SQLITE_CONNECT_TIMEOUT_S) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS};")
            await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            yield conn

    async def _run_write(self, fn: Callable[[aiosqlite.Connection], Awaitable[_T]]) -> _T:
        async with self._write_lock:
            last_exc: Exception | None = None
            for attempt in range(_SQLITE_LOCK_MAX_RETRIES):
                try:
                    async with self._connect() as conn:
                        await conn.execute("BEGIN IMMEDIATE;")
                        try:
                            result = await fn(conn)
                            await conn.commit()
                            return result
                        except Exception:
                            await conn.rollback()
                            raise
                except sqlite3.OperationalError as exc:
                    last_exc = exc
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < (_SQLITE_LOCK_MAX_RETRIES - 1):
                        await asyncio.sleep(_SQLITE_LOCK_BACKOFF_S * (attempt + 1))
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("Write transaction failed unexpectedly")

    async def initialize(self) -> None:
        async with self._connect() as conn:
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    domain TEXT,
                    target TEXT,
                    pipeline_template TEXT,
                    conversation_id TEXT,
                    worktree_path TEXT,
                    branch_name TEXT,
                    touched_repos_json TEXT NOT NULL DEFAULT '[]',
                    max_usd REAL,
                    extra_usd_granted REAL NOT NULL DEFAULT 0.0,
                    review_gate INTEGER NOT NULL DEFAULT 0,
                    plan_mode INTEGER NOT NULL DEFAULT 0,
                    plan_markdown TEXT,
                    plan_approved INTEGER NOT NULL DEFAULT 0,
                    pending_question TEXT,
                    pending_interaction_json TEXT,
                    task_options_json TEXT NOT NULL DEFAULT '{}',
                    review_summary TEXT,
                    completion_report_json TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS work_units (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    target TEXT,
                    pipeline_template TEXT NOT NULL,
                    complexity TEXT NOT NULL,
                    skills_json TEXT NOT NULL DEFAULT '[]',
                    prompt TEXT NOT NULL,
                    key TEXT NOT NULL DEFAULT '',
                    depends_on_json TEXT NOT NULL DEFAULT '[]',
                    file_scopes_json TEXT NOT NULL DEFAULT '[]',
                    current_stage_idx INTEGER NOT NULL DEFAULT 0,
                    current_stage_name TEXT NOT NULL DEFAULT '',
                    gate_attempts_json TEXT NOT NULL DEFAULT '{}',
                    gate_attestations_json TEXT NOT NULL DEFAULT '{}',
                    last_file_modified_at REAL NOT NULL DEFAULT 0.0,
                    last_gate_passed_at REAL NOT NULL DEFAULT 0.0,
                    commit_sha TEXT,
                    status TEXT NOT NULL,
                    pause_reason TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    attempt INTEGER NOT NULL DEFAULT 1,
                    kind TEXT NOT NULL DEFAULT 'execution',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_work_units_task_id
                    ON work_units(task_id);

                CREATE TABLE IF NOT EXISTS work_unit_attempts (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    work_unit_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    stage_name TEXT NOT NULL DEFAULT '',
                    prompt TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_work_unit_attempts_wu_id
                    ON work_unit_attempts(work_unit_id);

                CREATE TABLE IF NOT EXISTS queued_followups (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_queued_followups_task_id
                    ON queued_followups(task_id);

                CREATE TABLE IF NOT EXISTS subagent_runs (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    work_unit_id TEXT,
                    role TEXT NOT NULL,
                    model_alias TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    candidate_tokens INTEGER NOT NULL DEFAULT 0,
                    thoughts_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    usd_cost REAL NOT NULL DEFAULT 0.0,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS task_events (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    timestamp TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS task_messages (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS task_attachments (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    message_id TEXT,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    storage_relpath TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_task_attachments_task_id
                    ON task_attachments(task_id);

                CREATE INDEX IF NOT EXISTS idx_task_attachments_message_id
                    ON task_attachments(message_id);

                CREATE TABLE IF NOT EXISTS cost_ledger (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    subagent_run_id TEXT,
                    role TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL,
                    cached_tokens INTEGER NOT NULL,
                    candidate_tokens INTEGER NOT NULL,
                    thoughts_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    usd_cost REAL NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cost_ledger_task_id
                    ON cost_ledger(task_id);

                CREATE INDEX IF NOT EXISTS idx_cost_ledger_timestamp
                    ON cost_ledger(timestamp);

                CREATE TABLE IF NOT EXISTS model_pricing_cache (
                    model_id TEXT PRIMARY KEY,
                    input_cost_per_1m REAL NOT NULL,
                    cached_input_cost_per_1m REAL NOT NULL,
                    output_cost_per_1m REAL NOT NULL,
                    thinking_cost_per_1m REAL NOT NULL,
                    source TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS knowledge_entries (
                    id TEXT PRIMARY KEY,
                    domain TEXT NOT NULL,
                    target TEXT NOT NULL,
                    issue TEXT NOT NULL,
                    resolution TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    capture_type TEXT NOT NULL,
                    embedding_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runtime_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS monthly_spend (
                    month TEXT PRIMARY KEY,
                    total_usd REAL NOT NULL DEFAULT 0.0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    candidate_tokens INTEGER NOT NULL DEFAULT 0,
                    thoughts_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_spend (
                    day TEXT PRIMARY KEY,
                    total_usd REAL NOT NULL DEFAULT 0.0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    candidate_tokens INTEGER NOT NULL DEFAULT 0,
                    thoughts_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS package_watch_runs (
                    id TEXT PRIMARY KEY,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    total_packages INTEGER NOT NULL DEFAULT 0,
                    checked_count INTEGER NOT NULL DEFAULT 0,
                    updates_available INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS package_updates (
                    package_name TEXT PRIMARY KEY,
                    group_name TEXT NOT NULL DEFAULT '',
                    current_version TEXT NOT NULL,
                    latest_version TEXT,
                    status TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    ignored_version TEXT,
                    session_id TEXT,
                    checked_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cve_scan_runs (
                    id TEXT PRIMARY KEY,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    total_packages INTEGER NOT NULL DEFAULT 0,
                    cve_count INTEGER NOT NULL DEFAULT 0,
                    critical_count INTEGER NOT NULL DEFAULT 0,
                    high_count INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS package_cves (
                    package_name TEXT NOT NULL,
                    cve_id TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'UNKNOWN',
                    installed_version TEXT NOT NULL DEFAULT '',
                    fixed_version TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    session_id TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    PRIMARY KEY (package_name, cve_id)
                );

                CREATE TABLE IF NOT EXISTS session_pull_requests (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    repo TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    gh_repo TEXT NOT NULL DEFAULT '',
                    number INTEGER NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    branch TEXT NOT NULL DEFAULT '',
                    base TEXT NOT NULL DEFAULT 'main',
                    state TEXT NOT NULL DEFAULT 'open',
                    checks_status TEXT NOT NULL DEFAULT 'unknown',
                    head_sha TEXT NOT NULL DEFAULT '',
                    dispatched_event_keys_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (task_id, owner, gh_repo, number),
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_session_pull_requests_task_id
                    ON session_pull_requests(task_id);

                CREATE INDEX IF NOT EXISTS idx_session_pull_requests_state
                    ON session_pull_requests(state);

                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                    entry_id UNINDEXED,
                    domain,
                    target,
                    issue,
                    resolution
                );
                """
            )
            await self._ensure_columns(
                conn,
                "work_units",
                (
                    ("skills_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("key", "TEXT NOT NULL DEFAULT ''"),
                    ("depends_on_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("file_scopes_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("gate_attestations_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("pause_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("attempt", "INTEGER NOT NULL DEFAULT 1"),
                    ("kind", "TEXT NOT NULL DEFAULT 'execution'"),
                    ("created_at", "TEXT NOT NULL DEFAULT ''"),
                    ("updated_at", "TEXT NOT NULL DEFAULT ''"),
                ),
            )
            await self._ensure_columns(
                conn,
                "subagent_runs",
                (
                    ("attempt", "INTEGER NOT NULL DEFAULT 1"),
                ),
            )
            await self._ensure_columns(
                conn,
                "tasks",
                (
                    ("review_gate", "INTEGER NOT NULL DEFAULT 0"),
                    ("plan_mode", "INTEGER NOT NULL DEFAULT 0"),
                    ("plan_markdown", "TEXT"),
                    ("plan_approved", "INTEGER NOT NULL DEFAULT 0"),
                    ("pending_interaction_json", "TEXT"),
                    ("task_options_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("completion_report_json", "TEXT"),
                ),
            )
            await self._migrate_cost_ledger_drop_cascade(conn)
            await self._migrate_legacy_dag_and_work_units(conn)
            await self._backfill_period_spend_from_ledger(conn)
            await conn.commit()

    @staticmethod
    async def _migrate_cost_ledger_drop_cascade(conn: aiosqlite.Connection) -> None:
        """Drop legacy ON DELETE CASCADE FK on cost_ledger so deleting sessions preserves breakdowns."""
        fk_cur = await conn.execute("PRAGMA foreign_key_list(cost_ledger)")
        fks = await fk_cur.fetchall()
        if not fks:
            return
        await conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cost_ledger_migrated (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    subagent_run_id TEXT,
                    role TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL,
                    cached_tokens INTEGER NOT NULL,
                    candidate_tokens INTEGER NOT NULL,
                    thoughts_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    usd_cost REAL NOT NULL,
                    timestamp TEXT NOT NULL
                );
                INSERT OR IGNORE INTO cost_ledger_migrated (
                    id, task_id, subagent_run_id, role, model_id,
                    prompt_tokens, cached_tokens, candidate_tokens,
                    thoughts_tokens, total_tokens, usd_cost, timestamp
                )
                SELECT
                    id, task_id, subagent_run_id, role, model_id,
                    prompt_tokens, cached_tokens, candidate_tokens,
                    thoughts_tokens, total_tokens, usd_cost, timestamp
                FROM cost_ledger;
                DROP TABLE cost_ledger;
                ALTER TABLE cost_ledger_migrated RENAME TO cost_ledger;
                CREATE INDEX IF NOT EXISTS idx_cost_ledger_task_id ON cost_ledger(task_id);
                CREATE INDEX IF NOT EXISTS idx_cost_ledger_timestamp ON cost_ledger(timestamp);
                """
            )
        finally:
            await conn.execute("PRAGMA foreign_keys=ON;")

    async def _backfill_period_spend_from_ledger(self, conn: aiosqlite.Connection) -> None:
        """Idempotently backfill missing monthly_spend and daily_spend rows in billing timezone."""
        cur = await conn.execute(
            """
            SELECT usd_cost, prompt_tokens, cached_tokens,
                   candidate_tokens, thoughts_tokens, total_tokens, timestamp
            FROM cost_ledger
            WHERE length(timestamp) >= 7
            """
        )
        rows = await cur.fetchall()
        if not rows:
            return
        by_month: dict[str, list[float | int]] = {}
        by_day: dict[str, list[float | int]] = {}
        for r in rows:
            day_key, month_key = billing_day_and_month(str(r["timestamp"]), self.billing_timezone)
            for bucket, key in ((by_month, month_key), (by_day, day_key)):
                acc = bucket.setdefault(key, [0.0, 0, 0, 0, 0, 0])
                acc[0] = float(acc[0]) + float(r["usd_cost"])
                acc[1] = int(acc[1]) + int(r["prompt_tokens"])
                acc[2] = int(acc[2]) + int(r["cached_tokens"])
                acc[3] = int(acc[3]) + int(r["candidate_tokens"])
                acc[4] = int(acc[4]) + int(r["thoughts_tokens"])
                acc[5] = int(acc[5]) + int(r["total_tokens"])
        now = utcnow_iso()
        for month_key, vals in by_month.items():
            await conn.execute(
                """
                INSERT OR IGNORE INTO monthly_spend (
                    month, total_usd, prompt_tokens, cached_tokens,
                    candidate_tokens, thoughts_tokens, total_tokens, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (month_key, vals[0], vals[1], vals[2], vals[3], vals[4], vals[5], now),
            )
        for day_key, vals in by_day.items():
            await conn.execute(
                """
                INSERT OR IGNORE INTO daily_spend (
                    day, total_usd, prompt_tokens, cached_tokens,
                    candidate_tokens, thoughts_tokens, total_tokens, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (day_key, vals[0], vals[1], vals[2], vals[3], vals[4], vals[5], now),
            )

    @staticmethod
    async def _ensure_columns(
        conn: aiosqlite.Connection,
        table: str,
        columns: Sequence[tuple[str, str]],
    ) -> None:
        cursor = await conn.execute(f"PRAGMA table_info({table})")
        existing = {row[1] for row in await cursor.fetchall()}
        for col_name, col_def in columns:
            if col_name not in existing:
                await conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    @staticmethod
    async def _migrate_legacy_dag_and_work_units(conn: aiosqlite.Connection) -> None:
        """One-time idempotent migration collapsing legacy dag_nodes and superseded work_units."""
        now = utcnow_iso()
        cur_tables = await conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='dag_nodes'"
        )
        has_dag_nodes = (await cur_tables.fetchone()) is not None

        cur_wu_cols = await conn.execute("PRAGMA table_info(work_units)")
        wu_cols = {row[1] for row in await cur_wu_cols.fetchall()}
        has_dag_node_id = "dag_node_id" in wu_cols
        has_replaces = "replaces_work_unit_id" in wu_cols

        if has_dag_nodes:
            cur_nodes = await conn.execute("SELECT * FROM dag_nodes ORDER BY rowid ASC")
            dag_rows = await cur_nodes.fetchall()
            for node in dag_rows:
                node_id = node["id"]
                task_id = node["task_id"]
                node_key = node["node_key"] or ""
                deps_json = node["depends_on_json"] or "[]"
                scopes_json = node["file_scopes_json"] or "[]"
                active_wu_id = node["active_work_unit_id"]

                linked_wus: list[aiosqlite.Row] = []
                if has_dag_node_id:
                    c = await conn.execute(
                        "SELECT * FROM work_units WHERE task_id = ? AND dag_node_id = ? ORDER BY attempt ASC, rowid ASC",
                        (task_id, node_id),
                    )
                    linked_wus = list(await c.fetchall())
                if not linked_wus and active_wu_id:
                    c = await conn.execute(
                        "SELECT * FROM work_units WHERE id = ?",
                        (active_wu_id,),
                    )
                    row = await c.fetchone()
                    if row is not None:
                        linked_wus = [row]

                if not linked_wus:
                    raw_status = str(node["status"] or "PENDING").upper()
                    norm_status = normalize_work_unit_status(raw_status).value
                    new_wu_id = new_id("wu")
                    await conn.execute(
                        """
                        INSERT INTO work_units (
                            id, task_id, title, domain, target, pipeline_template, complexity,
                            skills_json, prompt, key, depends_on_json, file_scopes_json,
                            status, pause_reason, summary, attempt, kind, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 1, 'execution', ?, ?)
                        """,
                        (
                            new_wu_id,
                            task_id,
                            node["title"],
                            node["domain"],
                            node["target"],
                            node["pipeline_template"] or "",
                            node["complexity"] or "simple",
                            node["skills_json"] or "[]",
                            node["prompt"] or "",
                            node_key,
                            deps_json,
                            scopes_json,
                            norm_status,
                            node["created_at"] or now,
                            node["updated_at"] or now,
                        ),
                    )
                else:
                    # Pick winning WorkUnit: COMPLETED > RUNNING > active_work_unit_id > highest attempt
                    def _rank(r: aiosqlite.Row, target_id: str | None = active_wu_id) -> tuple[int, int, int]:
                        st = normalize_work_unit_status(r["status"]).value
                        is_done = 2 if st == WorkUnitStatus.COMPLETED.value else (1 if st == WorkUnitStatus.RUNNING.value else 0)
                        is_active = 1 if r["id"] == target_id else 0
                        att = int(r["attempt"] or 1)
                        return (is_done, is_active, att)

                    winner = max(linked_wus, key=_rank)
                    max_attempt = max(int(r["attempt"] or 1) for r in linked_wus)
                    await conn.execute(
                        """
                        UPDATE work_units
                        SET key = CASE WHEN key = '' THEN ? ELSE key END,
                            depends_on_json = CASE WHEN depends_on_json = '[]' THEN ? ELSE depends_on_json END,
                            file_scopes_json = CASE WHEN file_scopes_json = '[]' THEN ? ELSE file_scopes_json END,
                            attempt = ?,
                            updated_at = CASE WHEN updated_at = '' THEN ? ELSE updated_at END
                        WHERE id = ?
                        """,
                        (node_key, deps_json, scopes_json, max_attempt, now, winner["id"]),
                    )
                    for old in linked_wus:
                        if old["id"] == winner["id"]:
                            continue
                        old_attempt = int(old["attempt"] or 1)
                        await conn.execute(
                            """
                            INSERT OR IGNORE INTO work_unit_attempts (
                                id, task_id, work_unit_id, attempt, status, stage_name,
                                prompt, summary, commit_sha, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"att_{old['id']}",
                                task_id,
                                winner["id"],
                                old_attempt,
                                normalize_work_unit_status(old["status"]).value,
                                old["current_stage_name"] or "",
                                old["prompt"] or "",
                                old["summary"] or "",
                                old["commit_sha"],
                                now,
                            ),
                        )
                        await conn.execute(
                            "UPDATE subagent_runs SET work_unit_id = ?, attempt = ? WHERE work_unit_id = ?",
                            (winner["id"], old_attempt, old["id"]),
                        )
                        await conn.execute("DELETE FROM work_units WHERE id = ?", (old["id"],))
            await conn.execute("DROP TABLE IF EXISTS dag_nodes")

        # Also collapse any remaining replaces_work_unit_id chains (legacy non-DAG retries).
        if has_replaces:
            cur_rep = await conn.execute(
                "SELECT id, task_id, replaces_work_unit_id, attempt FROM work_units WHERE replaces_work_unit_id IS NOT NULL AND replaces_work_unit_id != ''"
            )
            rep_rows = await cur_rep.fetchall()
            for rep in rep_rows:
                old_id = rep["replaces_work_unit_id"]
                new_id_val = rep["id"]
                if not old_id or old_id == new_id_val:
                    continue
                c_old = await conn.execute("SELECT * FROM work_units WHERE id = ?", (old_id,))
                old = await c_old.fetchone()
                if old is None:
                    continue
                old_attempt = int(old["attempt"] or 1)
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO work_unit_attempts (
                        id, task_id, work_unit_id, attempt, status, stage_name,
                        prompt, summary, commit_sha, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"att_{old['id']}",
                        old["task_id"],
                        new_id_val,
                        old_attempt,
                        normalize_work_unit_status(old["status"]).value,
                        old["current_stage_name"] or "",
                        old["prompt"] or "",
                        old["summary"] or "",
                        old["commit_sha"],
                        now,
                    ),
                )
                await conn.execute(
                    "UPDATE subagent_runs SET work_unit_id = ?, attempt = ? WHERE work_unit_id = ?",
                    (new_id_val, old_attempt, old["id"]),
                )
                await conn.execute("DELETE FROM work_units WHERE id = ?", (old["id"],))

        # Normalize legacy WorkUnit status strings in place.
        await conn.execute(
            "UPDATE work_units SET status = 'COMPLETED' WHERE status IN ('COMMITTED', 'RESOLVED')"
        )
        await conn.execute(
            "UPDATE work_units SET status = 'PAUSED', pause_reason = CASE WHEN pause_reason = '' THEN 'budget' ELSE pause_reason END WHERE status = 'PAUSED_BUDGET'"
        )
        await conn.execute(
            "UPDATE work_units SET status = 'PAUSED', pause_reason = CASE WHEN pause_reason = '' THEN 'user_input' ELSE pause_reason END WHERE status = 'WAITING_FOR_INPUT'"
        )
        await conn.execute(
            "UPDATE work_units SET status = 'PENDING' WHERE status = 'BLOCKED'"
        )
        await conn.execute(
            "UPDATE work_units SET status = 'CANCELLED' WHERE status = 'SUPERSEDED'"
        )
        # Normalize legacy BLOCKED sessions to WAITING_FOR_INPUT.
        await conn.execute(
            """
            UPDATE tasks
            SET status = 'WAITING_FOR_INPUT',
                pending_question = COALESCE(NULLIF(pending_question, ''), NULLIF(error_message, ''), 'Session needs operator guidance to proceed.')
            WHERE status = 'BLOCKED'
            """
        )

    def _row_to_task(self, row: aiosqlite.Row) -> Task:
        raw_keys = row.keys()
        raw_status = row["status"]
        try:
            status = normalize_session_status(raw_status)
        except ValueError:
            status = TaskStatus.PAUSED
        pending_interaction = (
            json.loads(row["pending_interaction_json"])
            if "pending_interaction_json" in raw_keys and row["pending_interaction_json"]
            else None
        )
        task_options = (
            json.loads(row["task_options_json"])
            if "task_options_json" in raw_keys and row["task_options_json"]
            else {}
        )
        return Task(
            id=row["id"],
            title=row["title"],
            prompt=row["prompt"],
            status=status,
            mode=row["mode"],
            domain=row["domain"],
            target=row["target"],
            pipeline_template=row["pipeline_template"],
            conversation_id=row["conversation_id"],
            worktree_path=row["worktree_path"],
            branch_name=row["branch_name"],
            touched_repos=json.loads(row["touched_repos_json"]),
            max_usd=row["max_usd"],
            extra_usd_granted=float(row["extra_usd_granted"]),
            review_gate=bool(row["review_gate"]) if "review_gate" in raw_keys else False,
            plan_mode=bool(row["plan_mode"]) if "plan_mode" in raw_keys else False,
            plan_markdown=row["plan_markdown"] if "plan_markdown" in raw_keys else None,
            plan_approved=bool(row["plan_approved"]) if "plan_approved" in raw_keys else False,
            pending_question=row["pending_question"],
            pending_interaction=pending_interaction if isinstance(pending_interaction, dict) else None,
            task_options=dict(task_options) if isinstance(task_options, dict) else {},
            review_summary=row["review_summary"],
            completion_report=(
                json.loads(row["completion_report_json"])
                if "completion_report_json" in raw_keys and row["completion_report_json"]
                else None
            ),
            error_message=row["error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def upsert_task(self, task: Task) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            norm_status = normalize_session_status(task.status)
            task.status = norm_status
            await conn.execute(
                """
                INSERT INTO tasks (
                    id, title, prompt, status, mode, domain, target, pipeline_template,
                    conversation_id, worktree_path, branch_name, touched_repos_json,
                    max_usd, extra_usd_granted, review_gate, plan_mode, plan_markdown,
                    plan_approved, pending_question, pending_interaction_json,
                    task_options_json, review_summary,
                    completion_report_json, error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title,
                    prompt=excluded.prompt,
                    status=excluded.status,
                    mode=excluded.mode,
                    domain=excluded.domain,
                    target=excluded.target,
                    pipeline_template=excluded.pipeline_template,
                    conversation_id=excluded.conversation_id,
                    worktree_path=excluded.worktree_path,
                    branch_name=excluded.branch_name,
                    touched_repos_json=excluded.touched_repos_json,
                    max_usd=excluded.max_usd,
                    extra_usd_granted=excluded.extra_usd_granted,
                    review_gate=excluded.review_gate,
                    plan_mode=excluded.plan_mode,
                    plan_markdown=excluded.plan_markdown,
                    plan_approved=excluded.plan_approved,
                    pending_question=excluded.pending_question,
                    pending_interaction_json=excluded.pending_interaction_json,
                    task_options_json=excluded.task_options_json,
                    review_summary=excluded.review_summary,
                    completion_report_json=excluded.completion_report_json,
                    error_message=excluded.error_message,
                    updated_at=excluded.updated_at
                """,
                (
                    task.id,
                    task.title,
                    task.prompt,
                    norm_status.value,
                    task.mode,
                    task.domain,
                    task.target,
                    task.pipeline_template,
                    task.conversation_id,
                    task.worktree_path,
                    task.branch_name,
                    json.dumps(task.touched_repos),
                    task.max_usd,
                    task.extra_usd_granted,
                    int(bool(task.review_gate)),
                    int(bool(task.plan_mode)),
                    task.plan_markdown,
                    int(bool(task.plan_approved)),
                    task.pending_question,
                    (
                        json.dumps(task.pending_interaction)
                        if task.pending_interaction is not None
                        else None
                    ),
                    json.dumps(task.task_options or {}),
                    task.review_summary,
                    (
                        json.dumps(task.completion_report)
                        if task.completion_report is not None
                        else None
                    ),
                    task.error_message,
                    task.created_at,
                    task.updated_at,
                ),
            )

        await self._run_write(_op)

    async def patch_task(self, task_id: str, **fields: Any) -> Task | None:
        """Atomically update only the specified Task columns without clobbering concurrent writes."""
        if not fields:
            return await self.get_task(task_id)

        _COLUMN_MAP: dict[str, tuple[str, Callable[[Any], Any]]] = {
            "title": ("title", str),
            "prompt": ("prompt", str),
            "status": ("status", lambda v: normalize_session_status(v).value),
            "mode": ("mode", str),
            "domain": ("domain", lambda v: v),
            "target": ("target", lambda v: v),
            "pipeline_template": ("pipeline_template", lambda v: v),
            "conversation_id": ("conversation_id", lambda v: v),
            "worktree_path": ("worktree_path", lambda v: v),
            "branch_name": ("branch_name", lambda v: v),
            "touched_repos": ("touched_repos_json", lambda v: json.dumps(list(v or []))),
            "max_usd": ("max_usd", lambda v: v),
            "extra_usd_granted": ("extra_usd_granted", float),
            "review_gate": ("review_gate", lambda v: int(bool(v))),
            "plan_mode": ("plan_mode", lambda v: int(bool(v))),
            "plan_markdown": ("plan_markdown", lambda v: v),
            "plan_approved": ("plan_approved", lambda v: int(bool(v))),
            "pending_question": ("pending_question", lambda v: v),
            "pending_interaction": (
                "pending_interaction_json",
                lambda v: json.dumps(v) if v is not None else None,
            ),
            "task_options": ("task_options_json", lambda v: json.dumps(dict(v or {}))),
            "review_summary": ("review_summary", lambda v: v),
            "completion_report": (
                "completion_report_json",
                lambda v: json.dumps(v) if v is not None else None,
            ),
            "error_message": ("error_message", lambda v: v),
            "updated_at": ("updated_at", str),
        }

        unknown = set(fields) - set(_COLUMN_MAP)
        if unknown:
            raise ValueError(f"Unknown task patch field(s): {sorted(unknown)}")

        async def _op(conn: aiosqlite.Connection) -> Task | None:
            cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await cur.fetchone()
            if row is None:
                return None

            if "status" in fields:
                current_status = row["status"]
                target_status = validate_session_transition(
                    task_id, current_status, fields["status"]
                )
                fields["status"] = target_status

            if "updated_at" not in fields:
                fields["updated_at"] = utcnow_iso()

            set_clauses: list[str] = []
            params: list[Any] = []
            for key, val in fields.items():
                col_name, serializer = _COLUMN_MAP[key]
                set_clauses.append(f"{col_name} = ?")
                params.append(serializer(val))
            params.append(task_id)
            await conn.execute(
                f"UPDATE tasks SET {', '.join(set_clauses)} WHERE id = ?",
                tuple(params),
            )
            cur2 = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            updated_row = await cur2.fetchone()
            return self._row_to_task(updated_row) if updated_row else None

        return await self._run_write(_op)

    async def get_task(self, task_id: str) -> Task | None:
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
            row = await cursor.fetchone()
            return self._row_to_task(row) if row else None

    async def list_tasks(
        self,
        status: TaskStatus | None = None,
        *,
        limit: int | None = None,
        search: str | None = None,
        domain: str | None = None,
        mode: str | None = None,
    ) -> list[Task]:
        async with self._connect() as conn:
            clauses: list[str] = []
            params: list[object] = []
            if status is not None:
                clauses.append("status = ?")
                params.append(status.value)
            if domain:
                clauses.append("domain = ?")
                params.append(domain)
            if mode:
                clauses.append("mode = ?")
                params.append(mode)
            if search and search.strip():
                like = f"%{search.strip()}%"
                clauses.append(
                    "(id LIKE ? OR title LIKE ? OR prompt LIKE ? OR COALESCE(target, '') LIKE ?)"
                )
                params.extend([like, like, like, like])
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            limit_sql = ""
            if limit is not None:
                limit_sql = " LIMIT ?"
                params.append(limit)
            cursor = await conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY updated_at DESC, created_at DESC{limit_sql}",
                tuple(params),
            )
            rows = await cursor.fetchall()
            return [self._row_to_task(r) for r in rows]

    async def delete_task(self, task_id: str) -> bool:
        async def _op(conn: aiosqlite.Connection) -> bool:
            await conn.execute(
                "DELETE FROM session_pull_requests WHERE task_id = ?", (task_id,)
            )
            cursor = await conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            return cursor.rowcount > 0

        return await self._run_write(_op)

    async def get_setting(self, key: str) -> str | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT value FROM runtime_settings WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
            return str(row["value"]) if row else None

    async def set_setting(self, key: str, value: str) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO runtime_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=excluded.updated_at
                """,
                (key, value, utcnow_iso()),
            )

        await self._run_write(_op)

    async def append_task_message(self, message: TaskMessage) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO task_messages (id, task_id, sender, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    message.id,
                    message.task_id,
                    message.sender,
                    message.content,
                    message.created_at,
                ),
            )

        await self._run_write(_op)

    async def list_task_messages(
        self, task_id: str, limit: int = 200
    ) -> list[TaskMessage]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM task_messages WHERE task_id = ? ORDER BY rowid ASC LIMIT ?",
                (task_id, limit),
            )
            rows = await cursor.fetchall()
            return [
                TaskMessage(
                    id=r["id"],
                    task_id=r["task_id"],
                    sender=r["sender"],
                    content=r["content"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def _row_to_attachment(self, row: aiosqlite.Row) -> Attachment:
        return Attachment(
            id=row["id"],
            task_id=row["task_id"],
            message_id=row["message_id"],
            filename=row["filename"],
            mime_type=row["mime_type"],
            size_bytes=int(row["size_bytes"]),
            storage_relpath=row["storage_relpath"],
            created_at=row["created_at"],
        )

    async def save_attachments(self, attachments: Sequence[Attachment]) -> None:
        if not attachments:
            return

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.executemany(
                """
                INSERT INTO task_attachments (
                    id, task_id, message_id, filename, mime_type,
                    size_bytes, storage_relpath, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    message_id=excluded.message_id,
                    filename=excluded.filename,
                    mime_type=excluded.mime_type,
                    size_bytes=excluded.size_bytes,
                    storage_relpath=excluded.storage_relpath
                """,
                [
                    (
                        att.id,
                        att.task_id,
                        att.message_id,
                        att.filename,
                        att.mime_type,
                        int(att.size_bytes),
                        att.storage_relpath,
                        att.created_at,
                    )
                    for att in attachments
                ],
            )

        await self._run_write(_op)

    async def list_attachments(
        self, task_id: str, *, message_id: str | None = None
    ) -> list[Attachment]:
        async with self._connect() as conn:
            if message_id is not None:
                cursor = await conn.execute(
                    """
                    SELECT * FROM task_attachments
                    WHERE task_id = ? AND message_id = ?
                    ORDER BY rowid ASC
                    """,
                    (task_id, message_id),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM task_attachments
                    WHERE task_id = ?
                    ORDER BY rowid ASC
                    """,
                    (task_id,),
                )
            rows = await cursor.fetchall()
            return [self._row_to_attachment(r) for r in rows]

    async def get_attachment(
        self, task_id: str, attachment_id: str
    ) -> Attachment | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM task_attachments
                WHERE task_id = ? AND id = ?
                """,
                (task_id, attachment_id),
            )
            row = await cursor.fetchone()
            return self._row_to_attachment(row) if row else None

    async def delete_attachments(self, task_id: str) -> int:
        async def _op(conn: aiosqlite.Connection) -> int:
            cursor = await conn.execute(
                "DELETE FROM task_attachments WHERE task_id = ?",
                (task_id,),
            )
            return int(cursor.rowcount or 0)

        return await self._run_write(_op)

    async def get_session_stats(
        self, task_ids: Sequence[str]
    ) -> dict[str, tuple[int, int, float]]:
        if not task_ids:
            return {}
        placeholders = ", ".join("?" for _ in task_ids)
        params = tuple(task_ids)
        msg_counts: dict[str, int] = {}
        wu_counts: dict[str, int] = {}
        usd_totals: dict[str, float] = {}
        async with self._connect() as conn:
            cur_msg = await conn.execute(
                f"SELECT task_id, COUNT(*) AS cnt FROM task_messages WHERE task_id IN ({placeholders}) GROUP BY task_id",
                params,
            )
            for r in await cur_msg.fetchall():
                msg_counts[r["task_id"]] = int(r["cnt"])
            cur_wu = await conn.execute(
                f"SELECT task_id, COUNT(*) AS cnt FROM work_units WHERE task_id IN ({placeholders}) GROUP BY task_id",
                params,
            )
            for r in await cur_wu.fetchall():
                wu_counts[r["task_id"]] = int(r["cnt"])
            cur_cost = await conn.execute(
                f"SELECT task_id, COALESCE(SUM(usd_cost), 0.0) AS total FROM cost_ledger WHERE task_id IN ({placeholders}) GROUP BY task_id",
                params,
            )
            for r in await cur_cost.fetchall():
                usd_totals[r["task_id"]] = float(r["total"])
        return {
            tid: (msg_counts.get(tid, 0), wu_counts.get(tid, 0), usd_totals.get(tid, 0.0))
            for tid in task_ids
        }

    def _row_to_work_unit(self, row: aiosqlite.Row) -> WorkUnit:
        raw_keys = row.keys()
        skills = json.loads(row["skills_json"]) if "skills_json" in raw_keys and row["skills_json"] else []
        depends_on = (
            json.loads(row["depends_on_json"])
            if "depends_on_json" in raw_keys and row["depends_on_json"]
            else []
        )
        file_scopes = (
            json.loads(row["file_scopes_json"])
            if "file_scopes_json" in raw_keys and row["file_scopes_json"]
            else []
        )
        return WorkUnit(
            id=row["id"],
            task_id=row["task_id"],
            title=row["title"],
            domain=row["domain"],
            target=row["target"],
            pipeline_template=row["pipeline_template"],
            complexity=row["complexity"],
            skills=list(skills),
            prompt=row["prompt"],
            key=(row["key"] or "") if "key" in raw_keys else "",
            depends_on=list(depends_on),
            file_scopes=list(file_scopes),
            current_stage_idx=int(row["current_stage_idx"]),
            current_stage_name=row["current_stage_name"],
            gate_attempts=json.loads(row["gate_attempts_json"]),
            gate_attestations=(
                json.loads(row["gate_attestations_json"])
                if "gate_attestations_json" in raw_keys and row["gate_attestations_json"]
                else {}
            ),
            last_file_modified_at=float(row["last_file_modified_at"]),
            last_gate_passed_at=float(row["last_gate_passed_at"]),
            commit_sha=row["commit_sha"],
            status=normalize_work_unit_status(row["status"]).value,
            pause_reason=(row["pause_reason"] or "") if "pause_reason" in raw_keys else "",
            summary=row["summary"],
            attempt=int(row["attempt"]) if "attempt" in raw_keys and row["attempt"] is not None else 1,
            kind=(row["kind"] or "execution") if "kind" in raw_keys else "execution",
            created_at=(row["created_at"] or "") if "created_at" in raw_keys else "",
            updated_at=(row["updated_at"] or "") if "updated_at" in raw_keys else "",
        )

    async def upsert_work_unit(self, work_unit: WorkUnit) -> None:
        await self.upsert_work_units([work_unit])

    async def upsert_work_units(self, work_units: Sequence[WorkUnit]) -> None:
        if not work_units:
            return

        async def _op(conn: aiosqlite.Connection) -> None:
            now = utcnow_iso()
            for work_unit in work_units:
                norm_status = normalize_work_unit_status(work_unit.status).value
                work_unit.status = norm_status
                if not work_unit.created_at:
                    work_unit.created_at = now
                work_unit.updated_at = now
                await conn.execute(
                    """
                    INSERT INTO work_units (
                        id, task_id, title, domain, target, pipeline_template, complexity,
                        skills_json, prompt, key, depends_on_json, file_scopes_json,
                        current_stage_idx, current_stage_name, gate_attempts_json,
                        gate_attestations_json,
                        last_file_modified_at, last_gate_passed_at, commit_sha,
                        status, pause_reason, summary, attempt, kind, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title=excluded.title,
                        domain=excluded.domain,
                        target=excluded.target,
                        pipeline_template=excluded.pipeline_template,
                        complexity=excluded.complexity,
                        skills_json=excluded.skills_json,
                        prompt=excluded.prompt,
                        key=excluded.key,
                        depends_on_json=excluded.depends_on_json,
                        file_scopes_json=excluded.file_scopes_json,
                        current_stage_idx=excluded.current_stage_idx,
                        current_stage_name=excluded.current_stage_name,
                        gate_attempts_json=excluded.gate_attempts_json,
                        gate_attestations_json=excluded.gate_attestations_json,
                        last_file_modified_at=excluded.last_file_modified_at,
                        last_gate_passed_at=excluded.last_gate_passed_at,
                        commit_sha=excluded.commit_sha,
                        status=excluded.status,
                        pause_reason=excluded.pause_reason,
                        summary=excluded.summary,
                        attempt=excluded.attempt,
                        kind=excluded.kind,
                        updated_at=excluded.updated_at
                    """,
                    (
                        work_unit.id,
                        work_unit.task_id,
                        work_unit.title,
                        work_unit.domain,
                        work_unit.target,
                        work_unit.pipeline_template,
                        work_unit.complexity,
                        json.dumps(list(work_unit.skills)),
                        work_unit.prompt,
                        work_unit.key or "",
                        json.dumps(list(work_unit.depends_on)),
                        json.dumps(list(work_unit.file_scopes)),
                        work_unit.current_stage_idx,
                        work_unit.current_stage_name,
                        json.dumps(work_unit.gate_attempts),
                        json.dumps(work_unit.gate_attestations),
                        work_unit.last_file_modified_at,
                        work_unit.last_gate_passed_at,
                        work_unit.commit_sha,
                        norm_status,
                        work_unit.pause_reason or "",
                        work_unit.summary,
                        int(work_unit.attempt or 1),
                        work_unit.kind or "execution",
                        work_unit.created_at,
                        work_unit.updated_at,
                    ),
                )

        await self._run_write(_op)

    async def patch_work_unit(self, work_unit_id: str, **fields: Any) -> WorkUnit | None:
        """Atomically update only the specified WorkUnit columns with transition validation."""
        if not fields:
            return await self.get_work_unit(work_unit_id)

        _WU_COLUMN_MAP: dict[str, tuple[str, Callable[[Any], Any]]] = {
            "title": ("title", str),
            "domain": ("domain", str),
            "target": ("target", lambda v: v),
            "pipeline_template": ("pipeline_template", str),
            "complexity": ("complexity", str),
            "skills": ("skills_json", lambda v: json.dumps(list(v or []))),
            "prompt": ("prompt", str),
            "key": ("key", str),
            "depends_on": ("depends_on_json", lambda v: json.dumps(list(v or []))),
            "file_scopes": ("file_scopes_json", lambda v: json.dumps(list(v or []))),
            "current_stage_idx": ("current_stage_idx", int),
            "current_stage_name": ("current_stage_name", str),
            "gate_attempts": ("gate_attempts_json", lambda v: json.dumps(dict(v or {}))),
            "gate_attestations": ("gate_attestations_json", lambda v: json.dumps(dict(v or {}))),
            "last_file_modified_at": ("last_file_modified_at", float),
            "last_gate_passed_at": ("last_gate_passed_at", float),
            "commit_sha": ("commit_sha", lambda v: v),
            "status": ("status", lambda v: normalize_work_unit_status(v).value),
            "pause_reason": ("pause_reason", str),
            "summary": ("summary", str),
            "attempt": ("attempt", int),
            "kind": ("kind", str),
            "updated_at": ("updated_at", str),
        }

        unknown = set(fields) - set(_WU_COLUMN_MAP)
        if unknown:
            raise ValueError(f"Unknown work_unit patch field(s): {sorted(unknown)}")

        async def _op(conn: aiosqlite.Connection) -> WorkUnit | None:
            cur = await conn.execute(
                "SELECT * FROM work_units WHERE id = ?", (work_unit_id,)
            )
            row = await cur.fetchone()
            if row is None:
                return None

            if "status" in fields:
                target_status = validate_work_unit_transition(
                    work_unit_id, row["status"], fields["status"]
                )
                fields["status"] = target_status.value
                if target_status != WorkUnitStatus.PAUSED and "pause_reason" not in fields:
                    fields["pause_reason"] = ""

            if "updated_at" not in fields:
                fields["updated_at"] = utcnow_iso()

            set_clauses: list[str] = []
            params: list[Any] = []
            for key, val in fields.items():
                col_name, serializer = _WU_COLUMN_MAP[key]
                set_clauses.append(f"{col_name} = ?")
                params.append(serializer(val))
            params.append(work_unit_id)
            await conn.execute(
                f"UPDATE work_units SET {', '.join(set_clauses)} WHERE id = ?",
                tuple(params),
            )
            cur2 = await conn.execute(
                "SELECT * FROM work_units WHERE id = ?", (work_unit_id,)
            )
            updated_row = await cur2.fetchone()
            return self._row_to_work_unit(updated_row) if updated_row else None

        return await self._run_write(_op)

    async def get_work_unit(self, work_unit_id: str) -> WorkUnit | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM work_units WHERE id = ?", (work_unit_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_work_unit(row) if row else None

    async def list_work_units(self, task_id: str) -> list[WorkUnit]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM work_units WHERE task_id = ? ORDER BY rowid ASC",
                (task_id,),
            )
            return [self._row_to_work_unit(r) for r in await cursor.fetchall()]

    @staticmethod
    def _row_to_work_unit_attempt(row: aiosqlite.Row) -> WorkUnitAttempt:
        return WorkUnitAttempt(
            id=row["id"],
            task_id=row["task_id"],
            work_unit_id=row["work_unit_id"],
            attempt=int(row["attempt"]),
            status=normalize_work_unit_status(row["status"]).value,
            stage_name=row["stage_name"] or "",
            prompt=row["prompt"] or "",
            summary=row["summary"] or "",
            commit_sha=row["commit_sha"],
            created_at=row["created_at"],
        )

    async def record_work_unit_attempt(self, attempt: WorkUnitAttempt) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT OR REPLACE INTO work_unit_attempts (
                    id, task_id, work_unit_id, attempt, status, stage_name,
                    prompt, summary, commit_sha, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt.id,
                    attempt.task_id,
                    attempt.work_unit_id,
                    int(attempt.attempt),
                    normalize_work_unit_status(attempt.status).value,
                    attempt.stage_name,
                    attempt.prompt,
                    attempt.summary,
                    attempt.commit_sha,
                    attempt.created_at,
                ),
            )

        await self._run_write(_op)

    async def list_work_unit_attempts(
        self, task_id: str, *, work_unit_id: str | None = None
    ) -> list[WorkUnitAttempt]:
        async with self._connect() as conn:
            if work_unit_id:
                cursor = await conn.execute(
                    """
                    SELECT * FROM work_unit_attempts
                    WHERE task_id = ? AND work_unit_id = ?
                    ORDER BY attempt ASC, rowid ASC
                    """,
                    (task_id, work_unit_id),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM work_unit_attempts
                    WHERE task_id = ?
                    ORDER BY work_unit_id ASC, attempt ASC, rowid ASC
                    """,
                    (task_id,),
                )
            return [self._row_to_work_unit_attempt(r) for r in await cursor.fetchall()]

    async def retry_work_unit_in_place(
        self,
        work_unit_id: str,
        *,
        prompt: str | None = None,
        title: str | None = None,
        pipeline_template: str | None = None,
        complexity: str | None = None,
        skills: Sequence[str] | None = None,
        from_start: bool = False,
        archive_summary: str = "",
    ) -> tuple[WorkUnit, WorkUnitAttempt]:
        """Atomically archive the current attempt and reset the WorkUnit in place for attempt+1."""

        async def _op(conn: aiosqlite.Connection) -> tuple[WorkUnit, WorkUnitAttempt]:
            cur = await conn.execute(
                "SELECT * FROM work_units WHERE id = ?", (work_unit_id,)
            )
            row = await cur.fetchone()
            if row is None:
                raise KeyError(f"WorkUnit '{work_unit_id}' not found")
            wu = self._row_to_work_unit(row)
            validate_work_unit_transition(wu.id, wu.status, WorkUnitStatus.PENDING)

            now = utcnow_iso()
            archived = WorkUnitAttempt(
                id=new_id("att"),
                task_id=wu.task_id,
                work_unit_id=wu.id,
                attempt=int(wu.attempt or 1),
                status=wu.status,
                stage_name=wu.current_stage_name,
                prompt=wu.prompt,
                summary=(archive_summary or wu.summary or "")[:1000],
                commit_sha=wu.commit_sha,
                created_at=now,
            )
            await conn.execute(
                """
                INSERT INTO work_unit_attempts (
                    id, task_id, work_unit_id, attempt, status, stage_name,
                    prompt, summary, commit_sha, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    archived.id,
                    archived.task_id,
                    archived.work_unit_id,
                    archived.attempt,
                    archived.status,
                    archived.stage_name,
                    archived.prompt,
                    archived.summary,
                    archived.commit_sha,
                    archived.created_at,
                ),
            )

            next_attempt = archived.attempt + 1
            next_prompt = prompt if prompt is not None else wu.prompt
            next_title = title.strip() if title and title.strip() else wu.title
            next_template = (
                pipeline_template.strip()
                if pipeline_template and pipeline_template.strip()
                else wu.pipeline_template
            )
            next_complexity = (
                complexity.strip()
                if complexity and complexity.strip()
                else wu.complexity
            )
            next_skills = list(skills) if skills is not None else list(wu.skills)
            next_stage_idx = 0 if from_start else wu.current_stage_idx
            next_stage_name = "" if from_start else wu.current_stage_name
            next_gate_attempts = {} if from_start else dict(wu.gate_attempts)
            next_gate_attestations = {} if from_start else dict(wu.gate_attestations)

            await conn.execute(
                """
                UPDATE work_units
                SET title = ?,
                    pipeline_template = ?,
                    complexity = ?,
                    skills_json = ?,
                    prompt = ?,
                    current_stage_idx = ?,
                    current_stage_name = ?,
                    gate_attempts_json = ?,
                    gate_attestations_json = ?,
                    commit_sha = NULL,
                    status = ?,
                    pause_reason = '',
                    summary = '',
                    attempt = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    next_title,
                    next_template,
                    next_complexity,
                    json.dumps(next_skills),
                    next_prompt,
                    next_stage_idx,
                    next_stage_name,
                    json.dumps(next_gate_attempts),
                    json.dumps(next_gate_attestations),
                    WorkUnitStatus.PENDING.value,
                    next_attempt,
                    now,
                    wu.id,
                ),
            )
            cur2 = await conn.execute(
                "SELECT * FROM work_units WHERE id = ?", (wu.id,)
            )
            updated_row = await cur2.fetchone()
            assert updated_row is not None
            return self._row_to_work_unit(updated_row), archived

        return await self._run_write(_op)

    async def enqueue_followup(self, followup: QueuedFollowup) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO queued_followups (id, task_id, payload_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    followup.id,
                    followup.task_id,
                    json.dumps(followup.payload),
                    followup.created_at,
                ),
            )

        await self._run_write(_op)

    async def list_followups(self, task_id: str) -> list[QueuedFollowup]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM queued_followups WHERE task_id = ? ORDER BY rowid ASC",
                (task_id,),
            )
            rows = await cursor.fetchall()
            return [
                QueuedFollowup(
                    id=r["id"],
                    task_id=r["task_id"],
                    payload=json.loads(r["payload_json"] or "{}"),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def pop_next_followup(self, task_id: str) -> QueuedFollowup | None:
        async def _op(conn: aiosqlite.Connection) -> QueuedFollowup | None:
            cursor = await conn.execute(
                "SELECT * FROM queued_followups WHERE task_id = ? ORDER BY rowid ASC LIMIT 1",
                (task_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            await conn.execute("DELETE FROM queued_followups WHERE id = ?", (row["id"],))
            return QueuedFollowup(
                id=row["id"],
                task_id=row["task_id"],
                payload=json.loads(row["payload_json"] or "{}"),
                created_at=row["created_at"],
            )

        return await self._run_write(_op)

    async def clear_followups(self, task_id: str) -> int:
        async def _op(conn: aiosqlite.Connection) -> int:
            cursor = await conn.execute(
                "DELETE FROM queued_followups WHERE task_id = ?", (task_id,)
            )
            return max(0, cursor.rowcount)

        return await self._run_write(_op)

    async def upsert_subagent_run(self, run: SubagentRun) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO subagent_runs (
                    id, task_id, work_unit_id, role, model_alias, model_id, status,
                    prompt, summary, attempt, prompt_tokens, cached_tokens, candidate_tokens,
                    thoughts_tokens, total_tokens, usd_cost, started_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    summary=excluded.summary,
                    attempt=excluded.attempt,
                    prompt_tokens=excluded.prompt_tokens,
                    cached_tokens=excluded.cached_tokens,
                    candidate_tokens=excluded.candidate_tokens,
                    thoughts_tokens=excluded.thoughts_tokens,
                    total_tokens=excluded.total_tokens,
                    usd_cost=excluded.usd_cost,
                    completed_at=excluded.completed_at
                """,
                (
                    run.id,
                    run.task_id,
                    run.work_unit_id,
                    run.role.value,
                    run.model_alias,
                    run.model_id,
                    run.status,
                    run.prompt,
                    run.summary,
                    int(run.attempt or 1),
                    run.prompt_tokens,
                    run.cached_tokens,
                    run.candidate_tokens,
                    run.thoughts_tokens,
                    run.total_tokens,
                    run.usd_cost,
                    run.started_at,
                    run.completed_at,
                ),
            )

        await self._run_write(_op)

    async def list_subagent_runs(self, task_id: str) -> list[SubagentRun]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM subagent_runs WHERE task_id = ? ORDER BY started_at ASC",
                (task_id,),
            )
            rows = await cursor.fetchall()
            result: list[SubagentRun] = []
            for r in rows:
                raw_keys = r.keys()
                result.append(
                    SubagentRun(
                        id=r["id"],
                        task_id=r["task_id"],
                        work_unit_id=r["work_unit_id"],
                        role=AgentRole(r["role"]),
                        model_alias=r["model_alias"],
                        model_id=r["model_id"],
                        status=r["status"],
                        prompt=r["prompt"],
                        summary=r["summary"],
                        attempt=int(r["attempt"]) if "attempt" in raw_keys and r["attempt"] is not None else 1,
                        prompt_tokens=int(r["prompt_tokens"]),
                        cached_tokens=int(r["cached_tokens"]),
                        candidate_tokens=int(r["candidate_tokens"]),
                        thoughts_tokens=int(r["thoughts_tokens"]),
                        total_tokens=int(r["total_tokens"]),
                        usd_cost=float(r["usd_cost"]),
                        started_at=r["started_at"],
                        completed_at=r["completed_at"],
                    )
                )
            return result

    async def append_event(self, event: TaskEvent) -> int:
        async def _op(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(
                """
                INSERT INTO task_events (id, task_id, source, event_type, content, metadata_json, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.task_id,
                    event.source,
                    event.event_type,
                    event.content,
                    json.dumps(event.metadata),
                    event.timestamp,
                ),
            )
            return int(cur.lastrowid or 0)

        seq = await self._run_write(_op)
        if self.on_event_persisted is not None:
            self.on_event_persisted(seq, event)
        return seq

    @staticmethod
    def _row_to_task_event(row: aiosqlite.Row) -> TaskEvent:
        return TaskEvent(
            id=row["id"],
            task_id=row["task_id"],
            source=row["source"],
            event_type=row["event_type"],
            content=row["content"],
            metadata=json.loads(row["metadata_json"]),
            timestamp=row["timestamp"],
        )

    @staticmethod
    def _row_to_token_usage(row: aiosqlite.Row, *, short_cols: bool = False) -> TokenUsage:
        if short_cols:
            return TokenUsage(
                prompt_tokens=int(row["pt"]),
                cached_tokens=int(row["ct"]),
                candidate_tokens=int(row["cdt"]),
                thoughts_tokens=int(row["tt"]),
                total_tokens=int(row["tot"]),
            )
        return TokenUsage(
            prompt_tokens=int(row["prompt_tokens"]),
            cached_tokens=int(row["cached_tokens"]),
            candidate_tokens=int(row["candidate_tokens"]),
            thoughts_tokens=int(row["thoughts_tokens"]),
            total_tokens=int(row["total_tokens"]),
        )

    @staticmethod
    def _row_to_model_pricing(row: aiosqlite.Row) -> ModelPricing:
        return ModelPricing(
            model_id=row["model_id"],
            input_cost_per_1m=float(row["input_cost_per_1m"]),
            cached_input_cost_per_1m=float(row["cached_input_cost_per_1m"]),
            output_cost_per_1m=float(row["output_cost_per_1m"]),
            thinking_cost_per_1m=float(row["thinking_cost_per_1m"]),
            source=row["source"],
            fetched_at=row["fetched_at"],
        )

    async def list_events(self, task_id: str, limit: int = 200) -> list[TaskEvent]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY rowid ASC LIMIT ?",
                (task_id, limit),
            )
            rows = await cursor.fetchall()
            return [self._row_to_task_event(r) for r in rows]

    async def list_events_since(
        self,
        task_id: str | None = None,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> list[tuple[int, TaskEvent]]:
        async with self._connect() as conn:
            if task_id:
                cursor = await conn.execute(
                    """
                    SELECT rowid AS _seq, * FROM task_events
                    WHERE task_id = ? AND rowid > ?
                    ORDER BY rowid ASC LIMIT ?
                    """,
                    (task_id, after_seq, limit),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT rowid AS _seq, * FROM task_events
                    WHERE rowid > ?
                    ORDER BY rowid ASC LIMIT ?
                    """,
                    (after_seq, limit),
                )
            rows = await cursor.fetchall()
            return [(int(r["_seq"]), self._row_to_task_event(r)) for r in rows]

    @staticmethod
    async def _upsert_period_spend(
        conn: aiosqlite.Connection,
        *,
        table: str,
        key_col: str,
        key_val: str,
        entry: CostLedgerEntry,
        now: str,
    ) -> None:
        await conn.execute(
            f"""
            INSERT INTO {table} (
                {key_col}, total_usd, prompt_tokens, cached_tokens,
                candidate_tokens, thoughts_tokens, total_tokens, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT({key_col}) DO UPDATE SET
                total_usd = {table}.total_usd + excluded.total_usd,
                prompt_tokens = {table}.prompt_tokens + excluded.prompt_tokens,
                cached_tokens = {table}.cached_tokens + excluded.cached_tokens,
                candidate_tokens = {table}.candidate_tokens + excluded.candidate_tokens,
                thoughts_tokens = {table}.thoughts_tokens + excluded.thoughts_tokens,
                total_tokens = {table}.total_tokens + excluded.total_tokens,
                updated_at = excluded.updated_at
            """,
            (
                key_val,
                entry.usd_cost,
                entry.usage.prompt_tokens,
                entry.usage.cached_tokens,
                entry.usage.candidate_tokens,
                entry.usage.thoughts_tokens,
                entry.usage.total_tokens,
                now,
            ),
        )

    async def record_cost_entry(self, entry: CostLedgerEntry) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO cost_ledger (
                    id, task_id, subagent_run_id, role, model_id,
                    prompt_tokens, cached_tokens, candidate_tokens,
                    thoughts_tokens, total_tokens, usd_cost, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.id,
                    entry.task_id,
                    entry.subagent_run_id,
                    entry.role,
                    entry.model_id,
                    entry.usage.prompt_tokens,
                    entry.usage.cached_tokens,
                    entry.usage.candidate_tokens,
                    entry.usage.thoughts_tokens,
                    entry.usage.total_tokens,
                    entry.usd_cost,
                    entry.timestamp,
                ),
            )
            now = utcnow_iso()
            day, month = billing_day_and_month(
                entry.timestamp or now, self.billing_timezone
            )
            await self._upsert_period_spend(
                conn, table="monthly_spend", key_col="month", key_val=month, entry=entry, now=now
            )
            await self._upsert_period_spend(
                conn, table="daily_spend", key_col="day", key_val=day, entry=entry, now=now
            )

        await self._run_write(_op)

    async def list_cost_ledger(
        self, *, task_id: str | None = None, limit: int = 100
    ) -> list[CostLedgerEntry]:
        async with self._connect() as conn:
            if task_id:
                cursor = await conn.execute(
                    """
                    SELECT * FROM cost_ledger
                    WHERE task_id = ?
                    ORDER BY timestamp DESC, rowid DESC LIMIT ?
                    """,
                    (task_id, limit),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM cost_ledger
                    ORDER BY timestamp DESC, rowid DESC LIMIT ?
                    """,
                    (limit,),
                )
            rows = await cursor.fetchall()
            return [
                CostLedgerEntry(
                    id=r["id"],
                    task_id=r["task_id"],
                    subagent_run_id=r["subagent_run_id"],
                    role=r["role"],
                    model_id=r["model_id"],
                    usage=self._row_to_token_usage(r),
                    usd_cost=float(r["usd_cost"]),
                    timestamp=r["timestamp"],
                )
                for r in rows
            ]

    async def get_cost_breakdowns(self) -> dict[str, Any]:
        async with self._connect() as conn:
            cur_role = await conn.execute(
                """
                SELECT role, COUNT(*) AS turns, COALESCE(SUM(total_tokens), 0) AS tokens,
                       COALESCE(SUM(usd_cost), 0.0) AS usd
                FROM cost_ledger
                GROUP BY role
                ORDER BY usd DESC
                """
            )
            by_role = [
                {
                    "role": r["role"],
                    "turns": int(r["turns"]),
                    "total_tokens": int(r["tokens"]),
                    "usd_cost": float(r["usd"]),
                }
                for r in await cur_role.fetchall()
            ]
            cur_model = await conn.execute(
                """
                SELECT model_id, COUNT(*) AS turns, COALESCE(SUM(total_tokens), 0) AS tokens,
                       COALESCE(SUM(usd_cost), 0.0) AS usd
                FROM cost_ledger
                GROUP BY model_id
                ORDER BY usd DESC
                """
            )
            by_model = [
                {
                    "model_id": r["model_id"],
                    "turns": int(r["turns"]),
                    "total_tokens": int(r["tokens"]),
                    "usd_cost": float(r["usd"]),
                }
                for r in await cur_model.fetchall()
            ]
            cur_sess = await conn.execute(
                """
                SELECT c.task_id, COALESCE(t.title, c.task_id) AS title,
                       COALESCE(t.status, 'DELETED') AS status,
                       COUNT(*) AS turns, COALESCE(SUM(c.total_tokens), 0) AS tokens,
                       COALESCE(SUM(c.usd_cost), 0.0) AS usd
                FROM cost_ledger c
                LEFT JOIN tasks t ON t.id = c.task_id
                GROUP BY c.task_id
                ORDER BY usd DESC
                LIMIT 50
                """
            )
            by_session = [
                {
                    "task_id": r["task_id"],
                    "title": r["title"],
                    "status": r["status"],
                    "turns": int(r["turns"]),
                    "total_tokens": int(r["tokens"]),
                    "usd_cost": float(r["usd"]),
                }
                for r in await cur_sess.fetchall()
            ]
            return {
                "by_role": by_role,
                "by_model": by_model,
                "by_session": by_session,
            }

    async def get_task_usd_spent(self, task_id: str) -> float:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT COALESCE(SUM(usd_cost), 0.0) AS total FROM cost_ledger WHERE task_id = ?",
                (task_id,),
            )
            row = await cursor.fetchone()
            return float(row["total"]) if row else 0.0

    async def get_daily_usd_spent(self, day_prefix: str | None = None) -> float:
        prefix = (
            day_prefix[:10]
            if day_prefix
            else current_billing_day(self.billing_timezone)
        )
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT COALESCE(total_usd, 0.0) AS total FROM daily_spend WHERE day = ?",
                (prefix,),
            )
            row = await cursor.fetchone()
            return float(row["total"]) if row else 0.0

    async def get_monthly_usd_spent(self, month_prefix: str | None = None) -> float:
        prefix = (
            month_prefix[:7]
            if month_prefix
            else current_billing_month(self.billing_timezone)
        )
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT COALESCE(total_usd, 0.0) AS total FROM monthly_spend WHERE month = ?",
                (prefix,),
            )
            row = await cursor.fetchone()
            return float(row["total"]) if row else 0.0

    async def get_task_token_usage(self, task_id: str) -> TokenUsage:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    COALESCE(SUM(prompt_tokens), 0) AS pt,
                    COALESCE(SUM(cached_tokens), 0) AS ct,
                    COALESCE(SUM(candidate_tokens), 0) AS cdt,
                    COALESCE(SUM(thoughts_tokens), 0) AS tt,
                    COALESCE(SUM(total_tokens), 0) AS tot
                FROM cost_ledger WHERE task_id = ?
                """,
                (task_id,),
            )
            row = await cursor.fetchone()
            return self._row_to_token_usage(row, short_cols=True) if row else TokenUsage()

    async def get_daily_token_usage(self, day_prefix: str | None = None) -> TokenUsage:
        prefix = (
            day_prefix[:10]
            if day_prefix
            else current_billing_day(self.billing_timezone)
        )
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    prompt_tokens AS pt,
                    cached_tokens AS ct,
                    candidate_tokens AS cdt,
                    thoughts_tokens AS tt,
                    total_tokens AS tot
                FROM daily_spend WHERE day = ?
                """,
                (prefix,),
            )
            row = await cursor.fetchone()
            return self._row_to_token_usage(row, short_cols=True) if row else TokenUsage()

    async def get_monthly_token_usage(self, month_prefix: str | None = None) -> TokenUsage:
        prefix = (
            month_prefix[:7]
            if month_prefix
            else current_billing_month(self.billing_timezone)
        )
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    prompt_tokens AS pt,
                    cached_tokens AS ct,
                    candidate_tokens AS cdt,
                    thoughts_tokens AS tt,
                    total_tokens AS tot
                FROM monthly_spend WHERE month = ?
                """,
                (prefix,),
            )
            row = await cursor.fetchone()
            return self._row_to_token_usage(row, short_cols=True) if row else TokenUsage()

    async def list_daily_spend(
        self, month_prefix: str | None = None
    ) -> list[tuple[str, float, TokenUsage]]:
        prefix = (
            month_prefix[:7]
            if month_prefix
            else current_billing_month(self.billing_timezone)
        )
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    day,
                    total_usd,
                    prompt_tokens,
                    cached_tokens,
                    candidate_tokens,
                    thoughts_tokens,
                    total_tokens
                FROM daily_spend
                WHERE substr(day, 1, 7) = ?
                ORDER BY day ASC
                """,
                (prefix,),
            )
            rows = await cursor.fetchall()
            return [
                (
                    str(row["day"]),
                    float(row["total_usd"]),
                    self._row_to_token_usage(row),
                )
                for row in rows
            ]

    async def list_monthly_spend(self, limit: int = 12) -> list[tuple[str, float, TokenUsage]]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    month,
                    total_usd,
                    prompt_tokens,
                    cached_tokens,
                    candidate_tokens,
                    thoughts_tokens,
                    total_tokens
                FROM monthly_spend
                ORDER BY month DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
            return [
                (
                    str(row["month"]),
                    float(row["total_usd"]),
                    self._row_to_token_usage(row),
                )
                for row in rows
            ]

    async def reset_current_month_budget(
        self, month_prefix: str | None = None
    ) -> dict[str, int | float | str]:
        prefix = (
            month_prefix[:7]
            if month_prefix
            else current_billing_month(self.billing_timezone)
        )
        now = utcnow_iso()

        async def _op(conn: aiosqlite.Connection) -> dict[str, int | float | str]:
            cur_rows = await conn.execute("SELECT id, timestamp FROM cost_ledger")
            matching_ids = [
                str(r["id"])
                for r in await cur_rows.fetchall()
                if billing_day_and_month(str(r["timestamp"]), self.billing_timezone)[1] == prefix
            ]
            deleted_ledger_entries = 0
            for idx in range(0, len(matching_ids), 400):
                chunk = matching_ids[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                cur_del = await conn.execute(
                    f"DELETE FROM cost_ledger WHERE id IN ({placeholders})",
                    chunk,
                )
                deleted_ledger_entries += max(0, cur_del.rowcount)

            await conn.execute(
                "DELETE FROM monthly_spend WHERE month = ?",
                (prefix,),
            )

            await conn.execute(
                "DELETE FROM daily_spend WHERE substr(day, 1, 7) = ?",
                (prefix,),
            )

            cur_runs = await conn.execute(
                "SELECT id, started_at FROM subagent_runs WHERE usd_cost != 0.0"
            )
            matching_run_ids = [
                str(r["id"])
                for r in await cur_runs.fetchall()
                if billing_day_and_month(str(r["started_at"]), self.billing_timezone)[1] == prefix
            ]
            for idx in range(0, len(matching_run_ids), 400):
                chunk = matching_run_ids[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                await conn.execute(
                    f"UPDATE subagent_runs SET usd_cost = 0.0 WHERE id IN ({placeholders})",
                    chunk,
                )

            cur_tasks = await conn.execute(
                """
                UPDATE tasks
                SET extra_usd_granted = 0.0,
                    max_usd = NULL,
                    status = CASE
                        WHEN status = 'PAUSED_BUDGET' THEN 'RUNNING'
                        ELSE status
                    END,
                    error_message = CASE
                        WHEN status = 'PAUSED_BUDGET' THEN NULL
                        ELSE error_message
                    END,
                    updated_at = ?
                WHERE extra_usd_granted != 0.0
                   OR max_usd IS NOT NULL
                   OR status = 'PAUSED_BUDGET'
                """,
                (now,),
            )
            reset_tasks = max(0, cur_tasks.rowcount)

            await conn.execute(
                """
                UPDATE work_units
                SET status = 'PENDING'
                WHERE status IN ('BLOCKED_BUDGET', 'PAUSED_BUDGET')
                """
            )

            await conn.execute(
                "DELETE FROM runtime_settings WHERE key IN ('max_daily_usd', 'max_monthly_usd')"
            )
            return {
                "month": prefix,
                "deleted_ledger_entries": deleted_ledger_entries,
                "reset_tasks": reset_tasks,
            }

        return await self._run_write(_op)

    async def get_cached_pricing(
        self, model_id: str, *, max_age_hours: int = 24
    ) -> ModelPricing | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM model_pricing_cache WHERE model_id = ?", (model_id,)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            fetched_at = datetime.fromisoformat(row["fetched_at"])
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=UTC)
            if datetime.now(UTC) - fetched_at > timedelta(hours=max_age_hours):
                return None
            return self._row_to_model_pricing(row)

    async def upsert_cached_pricing(self, pricing: ModelPricing) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO model_pricing_cache (
                    model_id, input_cost_per_1m, cached_input_cost_per_1m,
                    output_cost_per_1m, thinking_cost_per_1m, source, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_id) DO UPDATE SET
                    input_cost_per_1m=excluded.input_cost_per_1m,
                    cached_input_cost_per_1m=excluded.cached_input_cost_per_1m,
                    output_cost_per_1m=excluded.output_cost_per_1m,
                    thinking_cost_per_1m=excluded.thinking_cost_per_1m,
                    source=excluded.source,
                    fetched_at=excluded.fetched_at
                """,
                (
                    pricing.model_id,
                    pricing.input_cost_per_1m,
                    pricing.cached_input_cost_per_1m,
                    pricing.output_cost_per_1m,
                    pricing.thinking_cost_per_1m,
                    pricing.source,
                    pricing.fetched_at,
                ),
            )

        await self._run_write(_op)

    async def list_cached_pricing(self) -> list[ModelPricing]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT * FROM model_pricing_cache ORDER BY model_id ASC"
            )
            rows = await cursor.fetchall()
            return [self._row_to_model_pricing(r) for r in rows]

    def _row_to_knowledge(self, row: aiosqlite.Row) -> KnowledgeEntry:
        emb_raw = json.loads(row["embedding_json"]) if row["embedding_json"] else []
        return KnowledgeEntry(
            id=row["id"],
            domain=row["domain"],
            target=row["target"],
            issue=row["issue"],
            resolution=row["resolution"],
            outcome=row["outcome"],
            capture_type=row["capture_type"],
            embedding=emb_raw if emb_raw else None,
            created_at=row["created_at"],
        )

    async def _sync_knowledge_indexes(
        self,
        conn: aiosqlite.Connection,
        entry: KnowledgeEntry,
        embedding: Sequence[float],
        *,
        delete_existing: bool = False,
    ) -> None:
        if delete_existing:
            await conn.execute(
                "DELETE FROM knowledge_fts WHERE entry_id = ?", (entry.id,)
            )
        await conn.execute(
            "INSERT INTO knowledge_fts (entry_id, domain, target, issue, resolution) VALUES (?, ?, ?, ?, ?)",
            (entry.id, entry.domain, entry.target, entry.issue, entry.resolution),
        )

    async def upsert_knowledge(self, entry: KnowledgeEntry) -> None:
        embedding = entry.embedding or compute_deterministic_embedding(
            f"{entry.domain} {entry.target} {entry.issue}\n{entry.resolution}",
            dimensions=self.embedding_dimensions,
        )

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO knowledge_entries (
                    id, domain, target, issue, resolution, outcome,
                    capture_type, embedding_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    domain=excluded.domain,
                    target=excluded.target,
                    issue=excluded.issue,
                    resolution=excluded.resolution,
                    outcome=excluded.outcome,
                    capture_type=excluded.capture_type,
                    embedding_json=excluded.embedding_json
                """,
                (
                    entry.id,
                    entry.domain,
                    entry.target,
                    entry.issue,
                    entry.resolution,
                    entry.outcome,
                    entry.capture_type,
                    json.dumps(list(embedding)),
                    entry.created_at,
                ),
            )
            await self._sync_knowledge_indexes(
                conn, entry, embedding, delete_existing=True
            )

        await self._run_write(_op)

    async def list_knowledge(
        self,
        *,
        domain: str | None = None,
        target: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
    ) -> list[KnowledgeEntry]:
        clauses: list[str] = []
        params: list[object] = []
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        if target:
            clauses.append("target = ?")
            params.append(target)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        async with self._connect() as conn:
            cursor = await conn.execute(
                f"SELECT * FROM knowledge_entries {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            )
            return [self._row_to_knowledge(r) for r in await cursor.fetchall()]

    async def delete_knowledge(self, entry_id: str) -> bool:
        async def _op(conn: aiosqlite.Connection) -> bool:
            await conn.execute(
                "DELETE FROM knowledge_fts WHERE entry_id = ?", (entry_id,)
            )
            cur = await conn.execute(
                "DELETE FROM knowledge_entries WHERE id = ?", (entry_id,)
            )
            return cur.rowcount > 0

        return await self._run_write(_op)

    async def replace_target_knowledge(
        self, domain: str, target: str, consolidated: KnowledgeEntry
    ) -> None:
        embedding = consolidated.embedding or compute_deterministic_embedding(
            f"{consolidated.domain} {consolidated.target} {consolidated.issue}\n{consolidated.resolution}",
            dimensions=self.embedding_dimensions,
        )

        async def _op(conn: aiosqlite.Connection) -> None:
            cursor = await conn.execute(
                "SELECT id FROM knowledge_entries WHERE domain = ? AND target = ?",
                (domain, target),
            )
            old_ids = [r["id"] for r in await cursor.fetchall()]
            for old_id in old_ids:
                await conn.execute(
                    "DELETE FROM knowledge_fts WHERE entry_id = ?", (old_id,)
                )
            await conn.execute(
                "DELETE FROM knowledge_entries WHERE domain = ? AND target = ?",
                (domain, target),
            )
            await conn.execute(
                """
                INSERT INTO knowledge_entries (
                    id, domain, target, issue, resolution, outcome,
                    capture_type, embedding_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    consolidated.id,
                    consolidated.domain,
                    consolidated.target,
                    consolidated.issue,
                    consolidated.resolution,
                    consolidated.outcome,
                    consolidated.capture_type,
                    json.dumps(list(embedding)),
                    consolidated.created_at,
                ),
            )
            await self._sync_knowledge_indexes(conn, consolidated, embedding)

        await self._run_write(_op)

    async def search_knowledge(
        self,
        query: str,
        *,
        query_embedding: Sequence[float] | None = None,
        domain: str | None = None,
        target: str | None = None,
        target_boost: str | None = None,
        limit: int = 5,
    ) -> list[KnowledgeEntry]:
        q_emb = list(
            query_embedding
            or compute_deterministic_embedding(
                query, dimensions=self.embedding_dimensions
            )
        )
        fts_query = sanitize_fts5_query(query)
        rrf_k = 60.0

        async with self._connect() as conn:
            clauses: list[str] = []
            params: list[object] = []
            if domain:
                clauses.append("domain = ?")
                params.append(domain)
            if target:
                clauses.append("target = ?")
                params.append(target)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cursor = await conn.execute(
                f"SELECT * FROM knowledge_entries {where}", tuple(params)
            )
            entries = {r["id"]: self._row_to_knowledge(r) for r in await cursor.fetchall()}
            if not entries:
                return []

            bm25_ranks: dict[str, int] = {}
            if fts_query:
                try:
                    fts_cursor = await conn.execute(
                        """
                        SELECT entry_id, bm25(knowledge_fts) AS rank_score
                        FROM knowledge_fts
                        WHERE knowledge_fts MATCH ?
                        ORDER BY rank_score ASC
                        LIMIT ?
                        """,
                        (fts_query, max(limit * 4, 20)),
                    )
                    rank = 1
                    for r in await fts_cursor.fetchall():
                        eid = r["entry_id"]
                        if eid in entries:
                            bm25_ranks[eid] = rank
                            rank += 1
                except Exception:
                    pass

            vec_ranks: dict[str, int] = {}
            scored_vecs: list[tuple[float, str]] = []
            for eid, entry in entries.items():
                if entry.embedding:
                    sim = _cosine_similarity(q_emb, entry.embedding)
                    if sim > 0.0:
                        scored_vecs.append((sim, eid))
            scored_vecs.sort(reverse=True)
            for rank_idx, (_, eid) in enumerate(scored_vecs, start=1):
                vec_ranks[eid] = rank_idx
            vec_backend = "python_cosine"

            cur_span = trace.get_current_span()
            if cur_span.is_recording():
                cur_span.set_attribute("kb.search_backend", f"fts5+{vec_backend}")
                cur_span.set_attribute("kb.fts_candidates", len(bm25_ranks))
                cur_span.set_attribute("kb.vec_candidates", len(vec_ranks))

            lowered_q = query.lower().strip()
            fused: list[tuple[float, str]] = []
            for eid, entry in entries.items():
                score = 0.0
                if eid in bm25_ranks:
                    score += 1.0 / (rrf_k + bm25_ranks[eid])
                if eid in vec_ranks:
                    score += 1.0 / (rrf_k + vec_ranks[eid])
                haystack = f"{entry.target} {entry.issue} {entry.resolution}".lower()
                if lowered_q and lowered_q in haystack:
                    score += 0.05
                effective_boost_target = target or target_boost
                if (
                    effective_boost_target
                    and entry.target.lower() == effective_boost_target.lower()
                ):
                    score += 0.02
                if score > 0.0:
                    fused.append((score, eid))

            fused.sort(reverse=True)
            return [entries[eid] for _, eid in fused[:limit]]

    async def checkpoint_wal(self) -> None:
        async with self._connect() as conn:
            await conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    async def reconcile_orphaned_state(self) -> tuple[list[Task], int]:
        """Mark stale RUNNING tasks and SubagentRuns from an unclean exit as PAUSED/INTERRUPTED."""

        async def _op(conn: aiosqlite.Connection) -> tuple[list[Task], int]:
            now = utcnow_iso()
            cur_tasks = await conn.execute(
                "SELECT * FROM tasks WHERE status = ?",
                (TaskStatus.RUNNING.value,),
            )
            stale_tasks = [self._row_to_task(r) for r in await cur_tasks.fetchall()]
            for task in stale_tasks:
                task.status = TaskStatus.PAUSED
                task.updated_at = now
                await conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (TaskStatus.PAUSED.value, now, task.id),
                )
                await conn.execute(
                    """
                    INSERT INTO task_events (id, task_id, source, event_type, content, metadata_json, timestamp)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id("evt"),
                        task.id,
                        "scheduler",
                        "STARTUP_RECONCILED",
                        "Session was left RUNNING from an unclean exit and transitioned to PAUSED.",
                        json.dumps({"previous_status": "RUNNING", "new_status": "PAUSED"}),
                        now,
                    ),
                )
                await conn.execute(
                    "UPDATE work_units SET status = 'PAUSED', pause_reason = 'shutdown', updated_at = ? WHERE task_id = ? AND status = 'RUNNING'",
                    (now, task.id),
                )

            cur_runs = await conn.execute(
                """
                UPDATE subagent_runs
                SET status = 'INTERRUPTED', completed_at = COALESCE(completed_at, ?)
                WHERE status = 'RUNNING'
                """,
                (now,),
            )
            interrupted_runs = max(0, cur_runs.rowcount)
            return stale_tasks, interrupted_runs

        return await self._run_write(_op)

    @staticmethod
    def _row_to_package_watch_run(row: aiosqlite.Row) -> PackageWatchRun:
        return PackageWatchRun(
            id=row["id"],
            trigger=row["trigger"],
            status=row["status"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            total_packages=int(row["total_packages"]),
            checked_count=int(row["checked_count"]),
            updates_available=int(row["updates_available"]),
            error_count=int(row["error_count"]),
            summary=row["summary"],
        )

    @staticmethod
    def _row_to_package_update(row: aiosqlite.Row) -> PackageUpdateRecord:
        try:
            status = PackageCheckStatus(row["status"])
        except ValueError:
            status = PackageCheckStatus.UNKNOWN
        return PackageUpdateRecord(
            package_name=row["package_name"],
            group_name=row["group_name"],
            current_version=row["current_version"],
            latest_version=row["latest_version"],
            status=status,
            provider=row["provider"],
            source_url=row["source_url"],
            error_message=row["error_message"],
            ignored_version=row["ignored_version"],
            session_id=row["session_id"],
            checked_at=row["checked_at"],
            updated_at=row["updated_at"],
        )

    async def upsert_package_watch_run(self, run: PackageWatchRun) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO package_watch_runs (
                    id, trigger, status, started_at, finished_at,
                    total_packages, checked_count, updates_available, error_count, summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    trigger = excluded.trigger,
                    status = excluded.status,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    total_packages = excluded.total_packages,
                    checked_count = excluded.checked_count,
                    updates_available = excluded.updates_available,
                    error_count = excluded.error_count,
                    summary = excluded.summary
                """,
                (
                    run.id,
                    run.trigger,
                    run.status,
                    run.started_at,
                    run.finished_at,
                    run.total_packages,
                    run.checked_count,
                    run.updates_available,
                    run.error_count,
                    run.summary,
                ),
            )

        await self._run_write(_op)

    async def list_package_watch_runs(self, limit: int = 20) -> list[PackageWatchRun]:
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM package_watch_runs
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (max(1, limit),),
            )
            return [self._row_to_package_watch_run(r) for r in await cur.fetchall()]

    async def get_latest_package_watch_run(self) -> PackageWatchRun | None:
        runs = await self.list_package_watch_runs(limit=1)
        return runs[0] if runs else None

    async def upsert_package_update(self, record: PackageUpdateRecord) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO package_updates (
                    package_name, group_name, current_version, latest_version,
                    status, provider, source_url, error_message,
                    ignored_version, session_id, checked_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(package_name) DO UPDATE SET
                    group_name = excluded.group_name,
                    current_version = excluded.current_version,
                    latest_version = excluded.latest_version,
                    status = excluded.status,
                    provider = excluded.provider,
                    source_url = excluded.source_url,
                    error_message = excluded.error_message,
                    ignored_version = excluded.ignored_version,
                    session_id = excluded.session_id,
                    checked_at = excluded.checked_at,
                    updated_at = excluded.updated_at
                """,
                (
                    record.package_name,
                    record.group_name,
                    record.current_version,
                    record.latest_version,
                    str(record.status),
                    record.provider,
                    record.source_url,
                    record.error_message,
                    record.ignored_version,
                    record.session_id,
                    record.checked_at,
                    record.updated_at,
                ),
            )

        await self._run_write(_op)

    async def get_package_update(self, package_name: str) -> PackageUpdateRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM package_updates WHERE package_name = ?",
                (package_name,),
            )
            row = await cur.fetchone()
            return self._row_to_package_update(row) if row is not None else None

    async def list_package_updates(
        self,
        *,
        status: str | None = None,
        group: str | None = None,
        query: str | None = None,
    ) -> list[PackageUpdateRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if group:
            clauses.append("group_name = ?")
            params.append(group.strip())
        if query:
            q_like = f"%{query.strip().lower()}%"
            clauses.append(
                "(LOWER(package_name) LIKE ? OR LOWER(group_name) LIKE ? OR LOWER(COALESCE(latest_version, '')) LIKE ?)"
            )
            params.extend([q_like, q_like, q_like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM package_updates {where} ORDER BY package_name ASC"
        async with self._connect() as conn:
            cur = await conn.execute(sql, tuple(params))
            return [self._row_to_package_update(r) for r in await cur.fetchall()]

    async def set_package_update_ignored(
        self,
        package_name: str,
        *,
        ignored: bool,
        version: str | None = None,
    ) -> PackageUpdateRecord | None:
        async def _op(conn: aiosqlite.Connection) -> PackageUpdateRecord | None:
            cur = await conn.execute(
                "SELECT * FROM package_updates WHERE package_name = ?",
                (package_name,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rec = self._row_to_package_update(row)
            now = utcnow_iso()
            if ignored:
                rec.ignored_version = version or rec.latest_version or rec.current_version
                rec.status = PackageCheckStatus.IGNORED
            else:
                rec.ignored_version = None
                if rec.session_id:
                    rec.status = PackageCheckStatus.SESSION_LAUNCHED
                elif rec.latest_version and rec.latest_version != rec.current_version:
                    rec.status = PackageCheckStatus.UPDATE_AVAILABLE
                elif rec.error_message:
                    rec.status = PackageCheckStatus.ERROR
                elif rec.latest_version:
                    rec.status = PackageCheckStatus.UP_TO_DATE
                else:
                    rec.status = PackageCheckStatus.UNKNOWN
            rec.updated_at = now
            await conn.execute(
                """
                UPDATE package_updates
                SET status = ?, ignored_version = ?, updated_at = ?
                WHERE package_name = ?
                """,
                (str(rec.status), rec.ignored_version, rec.updated_at, package_name),
            )
            return rec

        return await self._run_write(_op)

    async def link_package_update_session(
        self, package_name: str, session_id: str
    ) -> PackageUpdateRecord | None:
        async def _op(conn: aiosqlite.Connection) -> PackageUpdateRecord | None:
            cur = await conn.execute(
                "SELECT * FROM package_updates WHERE package_name = ?",
                (package_name,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rec = self._row_to_package_update(row)
            rec.session_id = session_id
            rec.status = PackageCheckStatus.SESSION_LAUNCHED
            rec.updated_at = utcnow_iso()
            await conn.execute(
                """
                UPDATE package_updates
                SET session_id = ?, status = ?, updated_at = ?
                WHERE package_name = ?
                """,
                (rec.session_id, str(rec.status), rec.updated_at, package_name),
            )
            return rec

        return await self._run_write(_op)

    @staticmethod
    def _row_to_cve_scan_run(row: aiosqlite.Row) -> CveScanRun:
        return CveScanRun(
            id=row["id"],
            trigger=row["trigger"],
            status=row["status"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            total_packages=int(row["total_packages"]),
            cve_count=int(row["cve_count"]),
            critical_count=int(row["critical_count"]),
            high_count=int(row["high_count"]),
            summary=row["summary"],
        )

    @staticmethod
    def _row_to_package_cve(row: aiosqlite.Row) -> PackageCveRecord:
        try:
            status = CveStatus(row["status"])
        except ValueError:
            status = CveStatus.OPEN
        return PackageCveRecord(
            package_name=row["package_name"],
            cve_id=row["cve_id"],
            severity=row["severity"],
            installed_version=row["installed_version"],
            fixed_version=row["fixed_version"],
            title=row["title"],
            url=row["url"],
            status=status,
            session_id=row["session_id"],
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
        )

    async def upsert_cve_scan_run(self, run: CveScanRun) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO cve_scan_runs (
                    id, trigger, status, started_at, finished_at,
                    total_packages, cve_count, critical_count, high_count, summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    trigger = excluded.trigger,
                    status = excluded.status,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    total_packages = excluded.total_packages,
                    cve_count = excluded.cve_count,
                    critical_count = excluded.critical_count,
                    high_count = excluded.high_count,
                    summary = excluded.summary
                """,
                (
                    run.id,
                    run.trigger,
                    run.status,
                    run.started_at,
                    run.finished_at,
                    run.total_packages,
                    run.cve_count,
                    run.critical_count,
                    run.high_count,
                    run.summary,
                ),
            )

        await self._run_write(_op)

    async def list_cve_scan_runs(self, limit: int = 20) -> list[CveScanRun]:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM cve_scan_runs ORDER BY started_at DESC LIMIT ?",
                (max(1, limit),),
            )
            return [self._row_to_cve_scan_run(r) for r in await cur.fetchall()]

    async def get_latest_cve_scan_run(self) -> CveScanRun | None:
        runs = await self.list_cve_scan_runs(limit=1)
        return runs[0] if runs else None

    async def upsert_package_cve(self, record: PackageCveRecord) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO package_cves (
                    package_name, cve_id, severity, installed_version, fixed_version,
                    title, url, status, session_id, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(package_name, cve_id) DO UPDATE SET
                    severity = excluded.severity,
                    installed_version = excluded.installed_version,
                    fixed_version = excluded.fixed_version,
                    title = excluded.title,
                    url = excluded.url,
                    status = excluded.status,
                    session_id = excluded.session_id,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    record.package_name,
                    record.cve_id,
                    record.severity,
                    record.installed_version,
                    record.fixed_version,
                    record.title,
                    record.url,
                    str(record.status),
                    record.session_id,
                    record.first_seen_at,
                    record.last_seen_at,
                ),
            )

        await self._run_write(_op)

    async def get_package_cve(
        self, package_name: str, cve_id: str
    ) -> PackageCveRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM package_cves WHERE package_name = ? AND cve_id = ?",
                (package_name, cve_id),
            )
            row = await cur.fetchone()
            return self._row_to_package_cve(row) if row is not None else None

    async def list_package_cves(
        self,
        *,
        package_name: str | None = None,
        severity: str | None = None,
        status: str | None = None,
    ) -> list[PackageCveRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if package_name:
            clauses.append("package_name = ?")
            params.append(package_name.strip())
        if severity:
            clauses.append("UPPER(severity) = ?")
            params.append(severity.strip().upper())
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM package_cves {where}
            ORDER BY
                CASE UPPER(severity)
                    WHEN 'CRITICAL' THEN 0
                    WHEN 'HIGH' THEN 1
                    WHEN 'MEDIUM' THEN 2
                    WHEN 'LOW' THEN 3
                    ELSE 4
                END,
                package_name ASC,
                cve_id ASC
        """
        async with self._connect() as conn:
            cur = await conn.execute(sql, tuple(params))
            return [self._row_to_package_cve(r) for r in await cur.fetchall()]

    async def set_package_cve_ignored(
        self, package_name: str, cve_id: str, *, ignored: bool
    ) -> PackageCveRecord | None:
        async def _op(conn: aiosqlite.Connection) -> PackageCveRecord | None:
            cur = await conn.execute(
                "SELECT * FROM package_cves WHERE package_name = ? AND cve_id = ?",
                (package_name, cve_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rec = self._row_to_package_cve(row)
            if ignored:
                rec.status = CveStatus.IGNORED
            else:
                rec.status = CveStatus.SESSION_LAUNCHED if rec.session_id else CveStatus.OPEN
            rec.last_seen_at = utcnow_iso()
            await conn.execute(
                "UPDATE package_cves SET status = ?, last_seen_at = ? WHERE package_name = ? AND cve_id = ?",
                (str(rec.status), rec.last_seen_at, package_name, cve_id),
            )
            return rec

        return await self._run_write(_op)

    async def link_package_cve_session(
        self, package_name: str, cve_id: str, session_id: str
    ) -> PackageCveRecord | None:
        async def _op(conn: aiosqlite.Connection) -> PackageCveRecord | None:
            cur = await conn.execute(
                "SELECT * FROM package_cves WHERE package_name = ? AND cve_id = ?",
                (package_name, cve_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rec = self._row_to_package_cve(row)
            rec.session_id = session_id
            rec.status = CveStatus.SESSION_LAUNCHED
            rec.last_seen_at = utcnow_iso()
            await conn.execute(
                "UPDATE package_cves SET session_id = ?, status = ?, last_seen_at = ? WHERE package_name = ? AND cve_id = ?",
                (rec.session_id, str(rec.status), rec.last_seen_at, package_name, cve_id),
            )
            return rec

        return await self._run_write(_op)

    async def resolve_missing_package_cves(
        self, active_pairs: set[tuple[str, str]], *, now: str
    ) -> int:
        async def _op(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(
                "SELECT package_name, cve_id FROM package_cves WHERE status IN ('open', 'session_launched')"
            )
            rows = await cur.fetchall()
            resolved_count = 0
            for r in rows:
                pair = (r["package_name"], r["cve_id"])
                if pair not in active_pairs:
                    await conn.execute(
                        "UPDATE package_cves SET status = ?, session_id = NULL, last_seen_at = ? WHERE package_name = ? AND cve_id = ?",
                        (str(CveStatus.RESOLVED), now, pair[0], pair[1]),
                    )
                    resolved_count += 1
            return resolved_count

        return await self._run_write(_op)

    @staticmethod
    def _row_to_session_pull_request(row: aiosqlite.Row) -> SessionPullRequest:
        raw_keys = row["dispatched_event_keys_json"]
        try:
            parsed_keys = json.loads(raw_keys) if raw_keys else []
        except (TypeError, json.JSONDecodeError):
            parsed_keys = []
        dispatched_keys = (
            [str(k) for k in parsed_keys if str(k)]
            if isinstance(parsed_keys, list)
            else []
        )
        return SessionPullRequest(
            id=row["id"],
            task_id=row["task_id"],
            repo=row["repo"],
            owner=row["owner"],
            gh_repo=row["gh_repo"],
            number=int(row["number"]),
            title=row["title"],
            url=row["url"],
            branch=row["branch"],
            base=row["base"],
            state=row["state"],
            checks_status=row["checks_status"],
            head_sha=row["head_sha"],
            dispatched_event_keys=dispatched_keys,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def upsert_session_pull_request(
        self, pr: SessionPullRequest
    ) -> SessionPullRequest:
        async def _op(conn: aiosqlite.Connection) -> SessionPullRequest:
            cur = await conn.execute(
                """
                SELECT * FROM session_pull_requests
                WHERE (task_id = ? AND owner = ? AND gh_repo = ? AND number = ?)
                   OR id = ?
                LIMIT 1
                """,
                (pr.task_id, pr.owner, pr.gh_repo, int(pr.number), pr.id),
            )
            existing_row = await cur.fetchone()
            now = utcnow_iso()
            if existing_row is not None:
                existing = self._row_to_session_pull_request(existing_row)
                merged_keys = list(
                    dict.fromkeys(
                        [*existing.dispatched_event_keys, *pr.dispatched_event_keys]
                    )
                )
                merged = SessionPullRequest(
                    id=existing.id,
                    task_id=pr.task_id,
                    repo=pr.repo or existing.repo,
                    owner=pr.owner or existing.owner,
                    gh_repo=pr.gh_repo or existing.gh_repo,
                    number=int(pr.number),
                    title=pr.title or existing.title,
                    url=pr.url or existing.url,
                    branch=pr.branch or existing.branch,
                    base=pr.base or existing.base or "main",
                    state=pr.state or existing.state or "open",
                    checks_status=(
                        pr.checks_status
                        if pr.checks_status and pr.checks_status != "unknown"
                        else existing.checks_status
                    ),
                    head_sha=pr.head_sha or existing.head_sha,
                    dispatched_event_keys=merged_keys,
                    created_at=existing.created_at,
                    updated_at=now,
                )
                await conn.execute(
                    """
                    UPDATE session_pull_requests
                    SET repo = ?,
                        owner = ?,
                        gh_repo = ?,
                        number = ?,
                        title = ?,
                        url = ?,
                        branch = ?,
                        base = ?,
                        state = ?,
                        checks_status = ?,
                        head_sha = ?,
                        dispatched_event_keys_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged.repo,
                        merged.owner,
                        merged.gh_repo,
                        merged.number,
                        merged.title,
                        merged.url,
                        merged.branch,
                        merged.base,
                        merged.state,
                        merged.checks_status,
                        merged.head_sha,
                        json.dumps(merged.dispatched_event_keys),
                        merged.updated_at,
                        merged.id,
                    ),
                )
                return merged

            pr_id = pr.id or new_id("pr")
            created_at = pr.created_at or now
            updated_at = pr.updated_at or now
            dedup_keys = list(dict.fromkeys(pr.dispatched_event_keys))
            saved = SessionPullRequest(
                id=pr_id,
                task_id=pr.task_id,
                repo=pr.repo,
                owner=pr.owner,
                gh_repo=pr.gh_repo,
                number=int(pr.number),
                title=pr.title,
                url=pr.url,
                branch=pr.branch,
                base=pr.base or "main",
                state=pr.state or "open",
                checks_status=pr.checks_status or "unknown",
                head_sha=pr.head_sha,
                dispatched_event_keys=dedup_keys,
                created_at=created_at,
                updated_at=updated_at,
            )
            await conn.execute(
                """
                INSERT INTO session_pull_requests (
                    id, task_id, repo, owner, gh_repo, number, title, url,
                    branch, base, state, checks_status, head_sha,
                    dispatched_event_keys_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    saved.id,
                    saved.task_id,
                    saved.repo,
                    saved.owner,
                    saved.gh_repo,
                    saved.number,
                    saved.title,
                    saved.url,
                    saved.branch,
                    saved.base,
                    saved.state,
                    saved.checks_status,
                    saved.head_sha,
                    json.dumps(saved.dispatched_event_keys),
                    saved.created_at,
                    saved.updated_at,
                ),
            )
            return saved

        return await self._run_write(_op)

    async def list_session_pull_requests(
        self, task_id: str
    ) -> list[SessionPullRequest]:
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM session_pull_requests
                WHERE task_id = ?
                ORDER BY created_at ASC, number ASC
                """,
                (task_id,),
            )
            return [self._row_to_session_pull_request(r) for r in await cur.fetchall()]

    async def list_session_pull_requests_for_tasks(
        self, task_ids: Sequence[str]
    ) -> dict[str, list[SessionPullRequest]]:
        if not task_ids:
            return {}
        placeholders = ", ".join("?" for _ in task_ids)
        out: dict[str, list[SessionPullRequest]] = {tid: [] for tid in task_ids}
        async with self._connect() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM session_pull_requests
                WHERE task_id IN ({placeholders})
                ORDER BY created_at ASC, number ASC
                """,
                tuple(task_ids),
            )
            for row in await cur.fetchall():
                pr = self._row_to_session_pull_request(row)
                out.setdefault(pr.task_id, []).append(pr)
        return out

    async def list_open_session_pull_requests(self) -> list[SessionPullRequest]:
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM session_pull_requests
                WHERE state = 'open'
                ORDER BY updated_at ASC, created_at ASC
                """
            )
            return [self._row_to_session_pull_request(r) for r in await cur.fetchall()]

    async def update_session_pull_request_state(
        self,
        pr_id: str,
        *,
        state: str | None = None,
        checks_status: str | None = None,
        head_sha: str | None = None,
        title: str | None = None,
        base: str | None = None,
        url: str | None = None,
    ) -> SessionPullRequest | None:
        async def _op(conn: aiosqlite.Connection) -> SessionPullRequest | None:
            cur = await conn.execute(
                "SELECT * FROM session_pull_requests WHERE id = ?",
                (pr_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rec = self._row_to_session_pull_request(row)
            if state is not None:
                rec.state = state
            if checks_status is not None:
                rec.checks_status = checks_status
            if head_sha is not None:
                rec.head_sha = head_sha
            if title is not None:
                rec.title = title
            if base is not None:
                rec.base = base
            if url is not None:
                rec.url = url
            rec.updated_at = utcnow_iso()
            await conn.execute(
                """
                UPDATE session_pull_requests
                SET state = ?, checks_status = ?, head_sha = ?, title = ?, base = ?, url = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    rec.state,
                    rec.checks_status,
                    rec.head_sha,
                    rec.title,
                    rec.base,
                    rec.url,
                    rec.updated_at,
                    pr_id,
                ),
            )
            return rec

        return await self._run_write(_op)

    async def mark_pr_events_dispatched(
        self, pr_id: str, event_keys: Sequence[str]
    ) -> SessionPullRequest | None:
        async def _op(conn: aiosqlite.Connection) -> SessionPullRequest | None:
            cur = await conn.execute(
                "SELECT * FROM session_pull_requests WHERE id = ?",
                (pr_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            rec = self._row_to_session_pull_request(row)
            merged_keys = list(
                dict.fromkeys([*rec.dispatched_event_keys, *(str(k) for k in event_keys if k)])
            )
            rec.dispatched_event_keys = merged_keys
            rec.updated_at = utcnow_iso()
            await conn.execute(
                """
                UPDATE session_pull_requests
                SET dispatched_event_keys_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(rec.dispatched_event_keys), rec.updated_at, pr_id),
            )
            return rec

        return await self._run_write(_op)
