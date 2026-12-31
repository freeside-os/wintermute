# Wintermute Platform: Architecture, ER Schema & Extension Manual

Welcome to the engineering and architecture manual for **Wintermute**, the autonomous AI development and packaging platform for Freeside OS.

Wintermute is built on the **Google Antigravity Python SDK** (`google-antigravity`) using a strict **Hexagonal (Ports & Adapters)** architecture so that domain state machines, cost accounting, and pipeline rules remain isolated from external I/O, SQLite, `just`, and git worktrees.

---

## 1. System Architecture & Main Pieces

### 1.1 Hexagonal Layer Topology

```mermaid
graph TD
    subgraph Inbound ["Inbound Adapters (CLI, REPL & Web Mission Control)"]
        CLI["wintermute exec / ui / sessions / budget / tools / pipelines / models / memory"]
        REPL["wintermute chat (Interactive REPL + Slash Commands)"]
        UI["Rich Terminal Renderers (ui.py)"]
        WEB["Web Mission Control & Admin (BlackSheep + Jinja2 + HTMX/Alpine/Pico + SSE)"]
    end

    subgraph Application ["Application Layer (Services & Protocol Ports)"]
        SCHED["SessionScheduler (Bounded Concurrency, HITL, Startup Reconciliation)"]
        BUS["EventBus (Bounded Per-Task & Global SSE Pub/Sub)"]
        SAS["SessionRunnerService (Coordinator / Tech Lead / Parallel Fan-Out)"]
        PIPE["WorkUnitPipelineEngine (Deterministic Stage-Gate Runner)"]
        COST["CostController (Task, Daily & Monthly Budgets + Ledger)"]
        KNOW["KnowledgeService (Hybrid RRF Priming & Consolidation)"]
        PORTS["Protocol Contracts (ports.py)"]
    end

    subgraph Domain ["Pure Domain Core (Zero External I/O)"]
        MODELS["Task, WorkUnit, SubagentRun, PipelineTemplate, StageSpec, KnowledgeEntry"]
        COSTMATH["TokenUsage, ModelPricing, BudgetPolicy, Deterministic Embeddings (cost.py)"]
        COMPACT["Diagnostic-Preserving Text & Diff Compaction (text_compaction.py)"]
    end

    subgraph Bootstrap ["Bootstrap & Configuration"]
        CFG["Hierarchical Config Loader (wintermute.toml + .wintermute/config.toml + agents/*.md + skills/*/SKILL.md)"]
        DI["AppContainer Dependency Wiring (container.py)"]
    end

    subgraph Outbound ["Outbound Adapters"]
        HARNESS["AntigravityHarnessAdapter (SDK Agent, Policies, Stop/Write/Interaction Hooks)"]
        RIG["RigToolSynthesizer (rig MCP Schema + Build Semaphores)"]
        SQLITE["SQLiteStorageAdapter (WAL + FTS5 + cosine)"]
        WORKTREE["WorktreeManagerAdapter (Lazy Git Worktrees / Direct Mode)"]
        PRICING["PricingCatalogAdapter (models.dev / LiteLLM / Tier Fallback)"]
    end

    CLI --> SAS
    REPL --> SAS
    WEB --> SCHED
    SCHED --> SAS
    SCHED --> BUS
    CLI --> UI
    REPL --> UI
    SAS --> PIPE
    SAS --> COST
    SAS --> KNOW
    PIPE --> PORTS
    PORTS -.-> HARNESS
    PORTS -.-> RIG
    PORTS -.-> SQLITE
    PORTS -.-> WORKTREE
    PORTS -.-> PRICING
    Application --> Domain
    DI --> Application
    DI --> Outbound
    DI --> CFG
```

### 1.2 Directory & File Map

| Path | Layer | Responsibility |
| :--- | :--- | :--- |
| [app/domain/models.py](../app/domain/models.py) | Domain | Consolidated 2-entity core (`Task`/`Session`, unified `WorkUnit` with `key`/`depends_on`/`file_scopes`/`pause_reason`, read-only `WorkUnitAttempt`, `QueuedFollowup`, `SubagentRun`, `TaskEvent`, `TaskMessage`, `KnowledgeEntry`) and enums (`TaskStatus`, `WorkUnitStatus`, `StageKind`, `AgentRole`). |
| [app/domain/session_state_machine.py](../app/domain/session_state_machine.py) | Domain | Strict `Session` (`Task`) lifecycle transition table (`VALID_SESSION_TRANSITIONS`, `StateTransitionError`). Session escalations/blockers converge to `WAITING_FOR_INPUT` with operator guidance rather than a separate `BLOCKED` state. |
| [app/domain/work_unit_state_machine.py](../app/domain/work_unit_state_machine.py) | Domain | Strictly separated 8-state `WorkUnit` execution machine (`PENDING`, `RUNNING`, `PAUSED`, `ESCALATED`, `COMPLETED`, `SKIPPED`, `FAILED`, `CANCELLED`), typed upward `WorkUnitOutcomeKind`, and live derived DAG readiness (`compute_work_unit_readiness`) with zero stored `BLOCKED` drift. |
| [app/domain/cost.py](../app/domain/cost.py) | Domain | `TokenUsage` math, `ModelPricing.calculate_usd()`, `CostLedgerEntry`, `BudgetPolicy`, `BudgetVerdict`, and offline `compute_deterministic_embedding()`. |
| [app/domain/text_compaction.py](../app/domain/text_compaction.py) | Domain | `compact_command_output()` and `compact_diff_output()` — trims noisy logs/diffs while preserving headers, compiler/test error lines, and tails. |
| [app/application/ports.py](../app/application/ports.py) | Application | `@runtime_checkable` `Protocol` interfaces (`AgentHarnessPort`, `StoragePort` with field-scoped `patch_task`/`patch_work_unit` and atomic `retry_work_unit_in_place`, `PricingCatalogPort`, `WorktreePort`, `WorkspaceToolProviderPort` / alias `JustToolProviderPort`) and callback types. |
| [app/application/session_reconciler.py](../app/application/session_reconciler.py) | Application | Pure, idempotent `reconcile_session()` + canonical `SessionSnapshot` projection shared identically by the Orchestrator ledger, Scheduler, and Web Mission Control, plus pre-turn `.git/index.lock` hygiene and guidance question synthesis. |
| [app/application/work_unit_executor.py](../app/application/work_unit_executor.py) | Application | Unified DAG-aware `WorkUnit` topological scheduler and bounded parallel batch executor with scope exclusivity locks. |
| [app/application/plan_mode.py](../app/application/plan_mode.py) | Application | Plan Mode approval detection, Q&A prefix routing, and structured approval prompt builders. |
| [app/application/session_runner_service.py](../app/application/session_runner_service.py) | Application | Thin turn runner driving Live In-Turn Orchestration (`dispatch_work_unit`, `submit_work_unit_dag`, in-place `retry_work_unit`/`replace_work_unit`, `skip_work_unit`, `cancel_work_unit`, `resolve_work_unit`, `commit_verified_work_unit`, `complete_session`), expired `conversation_id` rotation, and idempotent per-repo `approve_session`. |
| [app/application/scheduler.py](../app/application/scheduler.py) | Application | `SessionScheduler` enforcing `max_concurrent_tasks`, per-session `asyncio.Lock` serialization, SQLite-persisted `task_options`/`pending_interaction`/`queued_followups`, startup reconciliation, and a periodic drift + stall watchdog (`STAGE_STALLED`). |
| [app/application/event_bus.py](../app/application/event_bus.py) | Application | Bounded-queue in-process pub/sub `EventBus` bridging SQLite-persisted `TaskEvent` sequence IDs and live SSE frames, emitting `STATE_RESYNC` on subscriber queue overflow. |
| [app/application/pipeline.py](../app/application/pipeline.py) | Application | `WorkUnitPipelineEngine` state machine executing `agent`, `gate`, and `commit` stages with `@hooks.stop` edit verification and pre-commit guards. |
| [app/application/cost_service.py](../app/application/cost_service.py) | Application | `CostController` pre/post-turn budget checks, `PAUSED_BUDGET` state transitions, forward-looking task top-ups, daily limit persistence, and monthly budget/expense resets. |
| [app/application/knowledge_service.py](../app/application/knowledge_service.py) | Application | `KnowledgeService` context priming (`prime_context`), note recording (`record_note`), automatic target consolidation (`consolidate_target`), and `search_memory` / `save_memory_note` tools. |
| [app/bootstrap/config.py](../app/bootstrap/config.py) | Bootstrap | Loads and merges [wintermute.toml](../wintermute.toml) + `.wintermute/config.toml` (including `[workspace]` `app_data_dir`/`tool_output_max_tokens`, `[retry]`, `[network]` egress policy), `.env` files, `agents/<role>.md` YAML frontmatter, and `skills/*/SKILL.md`. |
| [app/bootstrap/telemetry.py](../app/bootstrap/telemetry.py) | Bootstrap | Configures OpenTelemetry (`TracerProvider`, `MeterProvider`, `LoggerProvider`), OTLP gRPC/HTTP export (code default `otlp.duck-hamlet.ts.net`, configured to `groundcontrol.duck-hamlet.ts.net` in `wintermute.toml`), `SystemMetricsInstrumentor`, `SQLite3Instrumentor`, `HTTPXClientInstrumentor`, `LoggingInstrumentor`, ASGI middleware helper, and Wintermute domain metrics. |
| [app/bootstrap/container.py](../app/bootstrap/container.py) | Bootstrap | `AppContainer` and `build_container()` wiring all ports, adapters, and OpenTelemetry lifecycle (`initialize` / `shutdown`). |
| [app/adapters/outbound/antigravity_harness.py](../app/adapters/outbound/antigravity_harness.py) | Outbound | Translates role configs into Antigravity SDK `LocalAgentConfig` (upfront `ModelTarget`, `TemplatedSystemInstructions`, `RetryConfig`, `ToolOutputTruncationConfig`, `.wintermute/appdata` isolation) / `LocalOpenAIAgentConfig` / `LiteRTAgentConfig`, builds exact allowlist/deny policies and scoped `SubagentConfig`s, wires runtime hooks (`stop`, `pre_tool_call_decide`, `post_tool_call`, `on_tool_error`, `on_interaction`, `on_compaction`), verifies `sandbox_status`, and streams telemetry chunks. |
| [app/adapters/outbound/rig_synthesizer.py](../app/adapters/outbound/rig_synthesizer.py) | Outbound | Introspects `rig`'s MCP/command schema into typed async `rig_*` Python tools (excluding `rig_bootstrap_*`, `rig_sandbox_*`, and `rig_shell`), exposes host-side `http_fetch`, normalizes `packages/<pkg>` targets, and enforces `asyncio.Semaphore` build locks. |
| [app/adapters/outbound/network_client.py](../app/adapters/outbound/network_client.py) | Outbound | Audited host-side `httpx` client (`NetworkEgressClient`) enforcing `[network]` domain allowlists/denylists and logging peer `ip:port`, status, and bytes to OpenTelemetry and SQLite `task_events` (`NETWORK_EGRESS`). |
| [app/adapters/outbound/sqlite_storage.py](../app/adapters/outbound/sqlite_storage.py) | Outbound | Unified `aiosqlite` persistence (WAL mode) + hybrid `FTS5` BM25 and pure-Python cosine similarity Reciprocal Rank Fusion (`k = 60`) search. |
| [app/adapters/outbound/worktree_manager.py](../app/adapters/outbound/worktree_manager.py) | Outbound | Per-task workspace isolation under `.wintermute/worktrees/<task_id>` with lazy `git worktree add` per sub-repo, symlinked shared host tools (`sandbox-root.tgz`, `straylight`, `fstools`), and hardlinked pre-built `build/packages/*.tar.gz` for container-safe copy-on-write builds. |
| [app/adapters/outbound/pricing_catalog.py](../app/adapters/outbound/pricing_catalog.py) | Outbound | Live pricing discovery from `models.dev` and LiteLLM JSON feeds with SQLite TTL caching, local zero-cost detection, and tier fallbacks. |
| [app/adapters/inbound/cli/main.py](../app/adapters/inbound/cli/main.py) | Inbound | Click CLI commands (`chat`, `exec`, `ui`, `sessions`, `budget`, `tools`, `pipelines`, `models`, `memory`) and interactive REPL loop with `active_server_lease` visibility. |
| [app/adapters/inbound/cli/ui.py](../app/adapters/inbound/cli/ui.py) | Inbound | Pure Rich `Panel` and `Table` renderers for terminal output. |
| [app/adapters/inbound/web/__init__.py](../app/adapters/inbound/web/__init__.py) | Inbound | BlackSheep + Uvicorn Web Mission Control & Admin server (`create_app`), Jinja2 + vendored Pico CSS / HTMX / Alpine.js UI, SSE `Last-Event-ID` streaming, CSRF/Bearer auth, and path canonicalization. |

---

## 2. Request & Pipeline Execution Flows

### 2.1 Live In-Turn Orchestration vs. Fast-Path Routing (`SessionRunnerService`)

When `pipeline.in_turn_orchestration = true` (default in [wintermute.toml](../wintermute.toml)), the Root Orchestrator (`orchestrator`) stays live in-loop across dispatch, recovery, and completion:
- **Live Progress & Read-Only Fan-Out:** `orchestrator` can update Mission Control via `update_focus` / `update_steps` (`ORCHESTRATOR_FOCUS` / `ORCHESTRATOR_STEPS` SSE events) and run parallel read-only investigations via `run_workflow` (`type_name="researcher"`). `_guard_run_workflow` enforces `workspace="inherit"` so [worktree_manager.py](../app/adapters/outbound/worktree_manager.py) remains the sole owner of multi-repo session worktrees.
- **Inline Gated Execution & Scope Exclusivity:** `dispatch_work_unit`, `dispatch_work_units`, and `submit_work_unit_dag` run `WorkUnitPipelineEngine` inline and return structured outcomes to `orchestrator` in the same turn. `submit_work_unit_dag` enforces `validate_dag()` (`file_scopes_overlap` + repo/target exclusivity), while parallel `dispatch_work_unit` / batch calls serialize on overlapping scopes via `_scope_lock_key(domain, target)`.
- **In-Turn Recovery & Review Lifecycle:** If a `WorkUnit` escalates, `orchestrator` can call `dispatch_troubleshooter`, `retry_work_unit`, `replace_work_unit`, `resolve_work_unit`, or `commit_verified_work_unit` in the same turn, then call `complete_session` (transitioning modified repos to `READY_FOR_REVIEW` for explicit user approval via `approve_session`).

```mermaid
sequenceDiagram
    actor User
    participant CLI as Inbound CLI / REPL / Web
    participant SAS as SessionRunnerService
    participant Orch as Orchestrator (neon, medium)
    participant Engine as WorkUnitPipelineEngine

    User->>CLI: Prompt (or /command)
    CLI->>SAS: execute_prompt(prompt, ...)
    SAS->>SAS: classify_request() -> RequestRoute
    alt Fast-Path (--fast-path, /fast-path on, or "fast_path:" prefix)
        SAS->>Engine: execute_work_unit(WorkUnit)
        Engine-->>SAS: PipelineRunResult
    else Live In-Turn Orchestration (default)
        SAS->>Orch: _run_orchestrator_turn() (persisted conversation_id)
        opt Read-Only Fan-Out
            Orch->>Orch: run_workflow(researcher, workspace="inherit")
        end
        alt Conversational Q&A / Plan Mode Proposal
            Orch-->>SAS: Direct response / ask_question (0 WorkUnits)
        else Inline WorkUnit / Batch / DAG Dispatch
            Orch->>SAS: dispatch_work_unit / dispatch_work_units / submit_work_unit_dag
            SAS->>Engine: execute gated pipeline(s) (scope-locked)
            Engine-->>SAS: PipelineRunResult(s)
            SAS-->>Orch: Structured outcome ledger
            opt In-Turn Escalation Recovery
                Orch->>SAS: dispatch_troubleshooter / retry_work_unit / replace_work_unit
                SAS-->>Orch: Recovery outcome
            end
            Orch->>SAS: complete_session(...) -> READY_FOR_REVIEW
        end
    end
    SAS-->>CLI: SessionRunResult
    CLI-->>User: Render Checklist, Ledger, Review Drawer & Cost Panel
```

### 2.2 Stage-Gate Pipeline State Machine (`WorkUnitPipelineEngine`)

Every `WorkUnit` executes a declarative `PipelineTemplate` defined in [wintermute.toml](../wintermute.toml):
1. **`AGENT` stage:**
   * Checks task and daily USD budgets via `CostController.check_budget()`.
   * Resolves the concrete `AgentRole` (e.g., `role = "coder"` maps to `doc_writer` when `domain == "docs"`, `senior_coder` when `complexity == "complex"`, or `junior_coder` when `complexity == "simple"`).
   * Builds an isolated stage prompt (`conversation_id = None`) combining stage instructions, explicit `WorkUnit.skills`, hybrid memory lessons (`KnowledgeService.prime_context`), optional `git diff` (`pass_git_diff = true`), failure output, and extracted package build logs (`attach_build_logs = true`).
   * Enforces `@hooks.stop` when `require_file_edits = true`: the agent cannot finish its turn unless files were modified in the worktree (either in the current turn or already present uncommitted in the worktree for that target) or it explicitly called `escalate_to_orchestrator`. During `write_tests`, `@hooks.pre_tool_call_decide` restricts edits to test files (`tests/`, `*_test.*`).
   * Evaluates structured `ReviewVerdict` (`approved`, `summary`, `issues`) on `reviewer` stages: when `approved = false`, emits `REVIEW_CHANGES_REQUESTED` and jumps to `on_fail_goto` (e.g. `implement` or `scaffold_or_edit`) with the reviewer's comments injected into the stage prompt so the original agent addresses them and re-runs validation; when `approved = true`, emits `REVIEW_APPROVED` and advances to `commit` (also retains `skip_next_gate_if_unmodified` for custom templates).
2. **`GATE` stage:**
   * Expands `@domain_test` (using `[pipeline.domain_test_targets]`) or explicit targets (`utils pkg verify`, `utils pkg resolve`, `build`; legacy `mod::target` mapped transparently) and runs them deterministically via `RigToolSynthesizer.run_validator()`.
   * On pass: updates `work_unit.last_gate_passed_at = time.time()` and advances.
   * On fail: increments `gate_attempts[stage.name]`. If attempts reach `max_retries_per_gate`, escalates to `orchestrator`; otherwise jumps to `on_fail_goto` (e.g., `troubleshoot_build`, which has `run_only_on_failure = true`).
3. **`COMMIT` stage:**
   * **Hard verification guard:** Refuses to commit and escalates if `work_unit.last_file_modified_at > work_unit.last_gate_passed_at`.
   * Commits changes in materialized sub-repositories with `git commit --no-gpg-sign -m "wintermute(<domain>): <title>"`.
   * When `capture_knowledge = true`, automatically records a lesson in the hybrid knowledge base.

---

## 3. Entity-Relationship Mapping & SQLite Table Schemas

All persistent state lives in `.wintermute/wintermute.db` managed by `SQLiteStorageAdapter` ([app/adapters/outbound/sqlite_storage.py](../app/adapters/outbound/sqlite_storage.py)) in SQLite `WAL` mode with `PRAGMA foreign_keys = ON`.

### 3.1 Entity-Relationship Diagram

```mermaid
erDiagram
    tasks ||--o{ work_units : "has (ON DELETE CASCADE)"
    tasks ||--o{ subagent_runs : "logs turns (ON DELETE CASCADE)"
    tasks ||--o{ task_events : "emits events (ON DELETE CASCADE)"
    tasks ||--o{ task_messages : "stores chat (ON DELETE CASCADE)"
    tasks |o--o{ cost_ledger : "attributed in (retained on session delete)"
    work_units |o--o{ subagent_runs : "executes stage turns (work_unit_id)"
    subagent_runs |o--o| cost_ledger : "billed in (subagent_run_id)"
    cost_ledger }o--|| daily_spend : "aggregates into (YYYY-MM-DD in billing_timezone)"
    cost_ledger }o--|| monthly_spend : "aggregates into (YYYY-MM in billing_timezone)"
    knowledge_entries ||--|| knowledge_fts : "indexed by entry_id (FTS5)"

    tasks {
        TEXT id PK "session_<12hex>"
        TEXT title "NOT NULL"
        TEXT prompt "NOT NULL"
        TEXT status "TaskStatus enum"
        TEXT mode "single | multi"
        TEXT domain "nullable"
        TEXT target "nullable"
        TEXT pipeline_template "nullable"
        TEXT conversation_id "36-char UUID4"
        TEXT worktree_path "nullable"
        TEXT branch_name "nullable"
        TEXT touched_repos_json "JSON list[str]"
        REAL max_usd "nullable override"
        REAL extra_usd_granted "DEFAULT 0.0"
        TEXT pending_question "nullable"
        TEXT review_summary "nullable"
        TEXT error_message "nullable"
        TEXT created_at "ISO-8601 UTC"
        TEXT updated_at "ISO-8601 UTC"
    }

    work_units {
        TEXT id PK "wu_<12hex>"
        TEXT task_id FK "tasks(id) CASCADE"
        TEXT title "NOT NULL"
        TEXT domain "NOT NULL"
        TEXT target "nullable"
        TEXT pipeline_template "NOT NULL"
        TEXT complexity "simple | complex"
        TEXT skills_json "JSON list[str]"
        TEXT prompt "NOT NULL"
        INTEGER current_stage_idx "DEFAULT 0"
        TEXT current_stage_name "DEFAULT ''"
        TEXT gate_attempts_json "JSON dict[str, int]"
        REAL last_file_modified_at "DEFAULT 0.0"
        REAL last_gate_passed_at "DEFAULT 0.0"
        TEXT commit_sha "nullable"
        TEXT status "PENDING | RUNNING | COMPLETED | ESCALATED | FAILED | PAUSED_BUDGET"
        TEXT summary "DEFAULT ''"
    }

    subagent_runs {
        TEXT id PK "run_<12hex>"
        TEXT task_id FK "tasks(id) CASCADE"
        TEXT work_unit_id "nullable (NULL for orchestrator turns)"
        TEXT role "AgentRole value"
        TEXT model_alias "NOT NULL"
        TEXT model_id "NOT NULL"
        TEXT status "RUNNING | COMPLETED"
        TEXT prompt "NOT NULL"
        TEXT summary "NOT NULL"
        INTEGER prompt_tokens "DEFAULT 0"
        INTEGER cached_tokens "DEFAULT 0"
        INTEGER candidate_tokens "DEFAULT 0"
        INTEGER thoughts_tokens "DEFAULT 0"
        INTEGER total_tokens "DEFAULT 0"
        REAL usd_cost "DEFAULT 0.0"
        TEXT started_at "ISO-8601 UTC"
        TEXT completed_at "nullable"
    }

    task_events {
        TEXT id PK "evt_<12hex>"
        TEXT task_id FK "tasks(id) CASCADE"
        TEXT source "NOT NULL"
        TEXT event_type "NOT NULL"
        TEXT content "NOT NULL"
        TEXT metadata_json "JSON dict"
        TEXT timestamp "ISO-8601 UTC"
    }

    task_messages {
        TEXT id PK "msg_<12hex>"
        TEXT task_id FK "tasks(id) CASCADE"
        TEXT sender "user | assistant"
        TEXT content "NOT NULL"
        TEXT created_at "ISO-8601 UTC"
    }

    cost_ledger {
        TEXT id PK "cost_<12hex>"
        TEXT task_id "session id or system:memory (no cascade delete)"
        TEXT subagent_run_id "nullable"
        TEXT role "NOT NULL"
        TEXT model_id "NOT NULL"
        INTEGER prompt_tokens "NOT NULL"
        INTEGER cached_tokens "NOT NULL"
        INTEGER candidate_tokens "NOT NULL"
        INTEGER thoughts_tokens "NOT NULL"
        INTEGER total_tokens "NOT NULL"
        REAL usd_cost "NOT NULL"
        TEXT timestamp "ISO-8601 UTC"
    }

    monthly_spend {
        TEXT month PK "YYYY-MM"
        REAL total_usd "DEFAULT 0.0"
        INTEGER prompt_tokens "DEFAULT 0"
        INTEGER cached_tokens "DEFAULT 0"
        INTEGER candidate_tokens "DEFAULT 0"
        INTEGER thoughts_tokens "DEFAULT 0"
        INTEGER total_tokens "DEFAULT 0"
        TEXT updated_at "ISO-8601 UTC"
    }

    model_pricing_cache {
        TEXT model_id PK
        REAL input_cost_per_1m "NOT NULL"
        REAL cached_input_cost_per_1m "NOT NULL"
        REAL output_cost_per_1m "NOT NULL"
        REAL thinking_cost_per_1m "NOT NULL"
        TEXT source "NOT NULL"
        TEXT fetched_at "ISO-8601 UTC"
    }

    runtime_settings {
        TEXT key PK
        TEXT value "NOT NULL"
        TEXT updated_at "ISO-8601 UTC"
    }

    knowledge_entries {
        TEXT id PK "know_<12hex>"
        TEXT domain "NOT NULL"
        TEXT target "NOT NULL"
        TEXT issue "NOT NULL"
        TEXT resolution "NOT NULL"
        TEXT outcome "NOT NULL"
        TEXT capture_type "explicit | automatic | consolidated"
        TEXT embedding_json "JSON list[float]"
        TEXT created_at "ISO-8601 UTC"
    }

    knowledge_fts {
        TEXT entry_id "UNINDEXED"
        TEXT domain "FTS5"
        TEXT target "FTS5"
        TEXT issue "FTS5"
        TEXT resolution "FTS5"
    }
```

### 3.2 Detailed Table Reference

| Table | Primary Key | Foreign Keys / Lifecycle | Domain Entity | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **`tasks`** | `id` (`session_<12hex>`, legacy `task_<12hex>`) | Root aggregate | `Task` (`Session`) | Represents a cross-process user session, worktree/branch, SDK `conversation_id`, persisted `task_options_json` & `pending_interaction_json`, status, and per-session budget top-ups (`extra_usd_granted`). Mutated via field-scoped `patch_task()`. |
| **`work_units`** | `id` (`wu_<12hex>`) | `task_id -> tasks(id) ON DELETE CASCADE` | `WorkUnit` | Unified DAG execution unit (`key`, `depends_on_json`, `file_scopes_json`, `domain`, `target`, `pipeline_template`, `pause_reason`, `attempt`). Retries update in place while archiving prior attempts into `work_unit_attempts`. |
| **`work_unit_attempts`** | `id` (`att_<12hex>`) | `task_id -> tasks(id) ON DELETE CASCADE` | `WorkUnitAttempt` | Append-only, read-only history of previous `WorkUnit` attempts (status, stage, prompt, summary, commit SHA) so retried work never leaves stale executable rows. |
| **`queued_followups`** | `id` (`fup_<12hex>`) | `task_id -> tasks(id) ON DELETE CASCADE` | `QueuedFollowup` | Persisted follow-up prompts and PR-watch CI jobs queued while a session is busy, surviving server restarts. |
| **`subagent_runs`** | `id` (`run_<12hex>`) | `task_id -> tasks(id) ON DELETE CASCADE` | `SubagentRun` | Per-turn execution record for an `AgentRole` (linked to `work_unit_id` for pipeline stages or `NULL` for `orchestrator` turns) with token and USD metrics. |
| **`task_events`** | `id` (`evt_<12hex>`) | `task_id -> tasks(id) ON DELETE CASCADE` | `TaskEvent` | Structured audit log (`STAGE_STARTED`, `GATE_PASSED`, `GATE_FAILED`, `PAUSED_BUDGET`, `BUDGET_GRANTED`, `WORK_UNIT_COMMITTED`, etc.). |
| **`task_messages`** | `id` (`msg_<12hex>`) | `task_id -> tasks(id) ON DELETE CASCADE` | `TaskMessage` | User and assistant transcript messages for session resumption (`sessions show`, `chat --resume`). |
| **`cost_ledger`** | `id` (`cost_<12hex>`) | Independent of `tasks` deletion | `CostLedgerEntry` | Granular per-turn (including interrupted/aborted partial turns and cloud memory embeddings) token and USD cost ledger used for session spend and role/model breakdowns. Survives session deletions; cleared on monthly budget reset. |
| **`daily_spend`** | `day` (`YYYY-MM-DD`) | Independent of `tasks` deletion | `tuple[str, float, TokenUsage]` | Persistent daily spend rollup bucketed in `[cost].billing_timezone` (default `America/Los_Angeles`), powering daily ceiling checks and the `/admin/budget` daily cost bar chart. |
| **`monthly_spend`** | `month` (`YYYY-MM`) | Independent of `tasks` deletion | `tuple[str, float, TokenUsage]` | Persistent monthly spend rollup bucketed in `[cost].billing_timezone` that survives session deletions (`sessions delete`), cleared only when `reset_current_month_budget` is invoked. |
| **`model_pricing_cache`** | `model_id` | Independent | `ModelPricing` | Caches per-1M token pricing rates fetched from `models.dev` or LiteLLM with TTL expiration (`pricing_cache_ttl_hours`). |
| **`runtime_settings`** | `key` | Independent | `str` | Key-value runtime overrides persisted across CLI restarts (e.g., `max_daily_usd` set via `/budget daily`). |
| **`knowledge_entries`** | `id` (`know_<12hex>`) | Independent | `KnowledgeEntry` | Canonical knowledge base storing troubleshooting/packaging lessons per `(domain, target)` along with 768-d JSON embeddings. |
| **`knowledge_fts`** | `entry_id` (`UNINDEXED`) | Synced with `knowledge_entries` | Virtual `fts5` | SQLite FTS5 full-text index over `domain`, `target`, `issue`, and `resolution` scored via `bm25(knowledge_fts)`. |

---

## 4. How to Extend Wintermute

### 4.1 How to Add a New Agent Role

Adding a new specialized agent role (for example, `security_auditor`) takes 4 steps:

1. **Register the Role Enum in [app/domain/models.py](../app/domain/models.py):**
   ```python
   class AgentRole(StrEnum):
       ORCHESTRATOR = "orchestrator"
       SENIOR_CODER = "senior_coder"
       JUNIOR_CODER = "junior_coder"
       TROUBLESHOOTER = "troubleshooter"
       RESEARCHER = "researcher"
       REVIEWER = "reviewer"
       DOC_WRITER = "doc_writer"
       SECURITY_AUDITOR = "security_auditor"
   ```

2. **Create the Role Definition File in `wintermute/agents/<role>.md`:**
   Create `wintermute/agents/security_auditor.md` with YAML frontmatter and Markdown system instructions:
   ```markdown
   ---
   name: security_auditor
   description: Audits package manifests and patches for CVE exposure and hardening flags.
   read_only: true
   skills:
     - packages-audit
     - cve-remediation
   allowed_tools:
     - "@read_only"
     - escalate_to_orchestrator
     - search_memory
     - view_file
     - list_directory
     - search_directory
     - find_file
   denied_tools:
     - edit_file
     - create_file
     - run_command
   ---

   # Security Auditor (`security_auditor`)

   You are Wintermute's **Security Auditor**...
   ```
   * **Tool Selector Reference:**
     * `"@domain"`: Grants all synthesized `rig_*` tools matching the active `WorkUnit.domain`.
     * `"@read_only"`: Grants all read-only `rig_*` tools (annotated `readOnlyHint`, plus legacy read-only targets such as `info`, `resolve`, `list`, `logs`, `audit`, `verify`, `verify-all`, `status`, `diff`, `checksum`).
     * Glob patterns: e.g., `"rig_utils_pkg_*"`.
     * `denied_tools` **always outranks** `allowed_tools`.
   * **Local Overrides:** You can override any role locally without touching git-tracked files by placing `.wintermute/agents/<role>.md` in the workspace.

3. **Configure Model & Budgets in [wintermute.toml](../wintermute.toml):**
   ```toml
   [agents.security_auditor]
   model = "hydrogen"
   thinking_level = "medium"
   max_model_calls = 15
   max_tool_calls = 30
   max_total_tokens = 120_000
   ```

4. **Wire into Pipelines or Subagent Delegation:**
   * **As a Pipeline Stage:** Reference `role = "security_auditor"` in any stage inside `[pipeline.templates.<name>]` in [wintermute.toml](../wintermute.toml).
   * **As an Invokable Subagent:** Add `security_auditor` to `allowed_subagents: [researcher, security_auditor]` in [agents/orchestrator.md](../agents/orchestrator.md) (or another parent agent). `AntigravityHarnessAdapter` automatically builds a `types.SubagentConfig` for it.

---

### 4.2 How to Add a New Skill (`skills/*/SKILL.md`)

Wintermute follows the open **[agentskills.io](https://agentskills.io)** specification:

1. **Create the Skill Directory & `SKILL.md`:**
   Create `wintermute/skills/<skill-name>/SKILL.md` (or `.wintermute/skills/<skill-name>/SKILL.md` for workspace-local skills).
   * **Strict Frontmatter Rule:** Include **only** `name` (must match the folder name) and `description` in the YAML frontmatter. Our test suite (`test_config_toml.py`) validates this invariant across all skills.
   ```markdown
   ---
   name: kernel-config
   description: Configure and verify Freeside Linux kernel Kconfig fragments and modules.
   ---

   # Freeside Kernel Configuration Workflow

   1. Inspect `packages/linux/package.manifest`...
   2. Verify via `rig_utils_pkg_verify(pkg_name="linux")`...
   ```

2. **Expose the Skill to Agent Roles:**
   Add `kernel-config` to the `skills:` frontmatter list in the relevant `wintermute/agents/<role>.md` files (e.g., `senior_coder.md`).
   * **How Skills are Loaded (Hybrid Mode):**
     1. **Progressive SDK Discovery:** `AntigravityHarnessAdapter` passes the role's skill directories via `skills_paths` to the Antigravity SDK so the agent can load them on demand.
     2. **Explicit Stage Injection:** When a `WorkUnit` has explicit skills bound (via `--skill kernel-config`, `dispatch_work_unit(..., skills="kernel-config")`, or prompt inference in `_infer_skills_from_prompt()`), `WorkUnitPipelineEngine._build_stage_prompt()` injects the skill's markdown body directly into the stage prompt.

---

### 4.3 How to Add New Tools (`rig_*` vs. Hexagonal Ports)

Wintermute uses a two-tier tool architecture:

#### Tier 1: Synthesized `rig_*` Tools (Preferred for OS / CLI / Build Workflows)
Agents are blocked from running raw `cargo`, `pytest`, `straylight`, or `fstools` shell commands (`should_block_raw_command`). Instead, `RigToolSynthesizer` automatically turns `rig` MCP commands into typed Python tools:
1. Add a command/subcommand with `@tool_meta` annotations in `rig`.
2. Mark read-only commands with `read_only=True` (surfaced as `readOnlyHint` for `researcher` and `orchestrator`; legacy fallback targets live in `_LEGACY_READ_ONLY` in [app/adapters/outbound/rig_synthesizer.py](../app/adapters/outbound/rig_synthesizer.py)).
3. If the command needs concurrency throttling (like heavy sandbox builds), assign its `lock_scope` and configure the scope under `[concurrency.build_locks]` in [wintermute.toml](../wintermute.toml).
4. Verify tool discovery with:
   ```bash
   just wintermute tools --role senior_coder --domain packages
   ```

#### Tier 2: Native Python / Hexagonal Tools
For tools backed by Wintermute's internal services (like `search_memory`, `save_memory_note`, `dispatch_work_unit`, `escalate_to_orchestrator`):
1. Define any required external I/O contract on a `Protocol` in [app/application/ports.py](../app/application/ports.py).
2. Implement the tool builder in the application service or `RigToolSynthesizer.get_tools_for()`.
3. Add the tool's exact name to `allowed_tools` in the appropriate `wintermute/agents/<role>.md` file (because `AntigravityHarnessAdapter` builds an exact allowlist policy ending with `policy.deny("*", name="deny_all")`).

---

### 4.4 How to Add or Customize a Stage-Gate Pipeline Template

Pipeline templates are 100% declarative in [wintermute.toml](../wintermute.toml) (or `.wintermute/config.toml`):

```toml
[pipeline.templates.custom_flow]
description = "Custom stage-gate workflow."
max_retries_per_gate = 3
stages = [
    { name = "implement", kind = "agent", role = "coder", require_file_edits = true, instruction_hint = "Implement the change." },
    { name = "verify", kind = "gate", validators = ["@domain_test"], on_fail_goto = "troubleshoot" },
    { name = "troubleshoot", kind = "agent", role = "troubleshooter", run_only_on_failure = true, attach_build_logs = true, on_complete_goto = "verify" },
    { name = "review", kind = "agent", role = "reviewer", read_only = true, pass_git_diff = true, on_fail_goto = "implement" },
    { name = "commit", kind = "commit", capture_knowledge = true },
]
```

**Stage Spec Attributes (`StageSpec`):**
* `kind`: `"agent"`, `"gate"`, or `"commit"`.
* `role`: `"coder"` (auto-resolves to `doc_writer`, `senior_coder`, or `junior_coder`), or any explicit `AgentRole`.
* `validators`: Tuple of `just` targets (e.g., `"pkg::verify"`) or `"@domain_test"` (expands via `[pipeline.domain_test_targets]`).
* `require_file_edits`: Enforces `@hooks.stop` and stage check requiring worktree file changes before advancing.
* `pass_git_diff`: Attaches compacted `git diff` of the worktree to the stage prompt.
* `skip_next_gate_if_unmodified`: Skips the immediately following `gate` stage when the agent makes zero file edits (legacy/custom templates).
* `run_only_on_failure`: Stage is skipped during normal linear progression and only entered via `on_fail_goto`.
* `attach_build_logs`: Automatically runs `pkg::logs` for `packages` work units and attaches the compacted log tail.
* `read_only`: Strips file-edit and shell-command capabilities for that stage.
* `on_fail_goto` / `on_complete_goto`: Target stage name for conditional or loop transitions (including routing rejected `reviewer` verdicts back to the implementing agent).
* `capture_knowledge`: Automatically records a knowledge base note upon `commit`.

---

## 5. Cost Accounting & Budget Management

Wintermute tracks token usage (`prompt_tokens`, `cached_tokens`, `candidate_tokens`, `thoughts_tokens`, `total_tokens`) and USD spend (including partial usage flushed from interrupted/retried turns, `ServiceTier.FLEX` discounts, and Gemini memory embeddings) bucketed in `[cost].billing_timezone` (default `America/Los_Angeles` to match Google AI Studio billing):
1. **Session (`Task`) Budget:** Controlled by `max_task_usd` in [wintermute.toml](../wintermute.toml) plus any per-session top-ups (`extra_usd_granted`).
2. **Daily Budget & Daily Cost Chart:** Controlled by `max_daily_usd` in [wintermute.toml](../wintermute.toml) or overridden persistently in `runtime_settings` via `/budget daily [+]<amount>`. Visualized per day of the selected month on `/admin/budget`.
3. **Monthly Spend & Breakdown Rollups:** Stored in `monthly_spend` (`YYYY-MM`), `daily_spend` (`YYYY-MM-DD`), and non-cascading `cost_ledger` rows so deleting old sessions preserves monthly, daily, role, and model accounting.

### Budget Commands (CLI & REPL)
* **Inspect costs & remaining budgets:**
  * REPL: `/cost [session_id]`
  * CLI: `just wintermute budget`
* **Grant forward-looking session budget:**
  * REPL: `/budget +5.00`
  * CLI: `just wintermute exec --resume <session_id> --budget-top-up 5.00`
* **Set or increase daily budget ceiling:**
  * REPL: `/budget daily 150` or `/budget daily +25`
* **Reset current month budget (forget all current-month expenses and any extra task/daily budget added):**
  * REPL: `/budget reset`
  * CLI: `just wintermute budget reset` (or `just wintermute budget reset --month YYYY-MM`)
