"""Single-agent request routing, execution, and budget resumption service."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.application.attachments import delete_task_attachments_dir
from app.application.cost_service import CostController
from app.application.pipeline import PipelineRunResult, WorkUnitPipelineEngine
from app.application.ports import (
    AgentHarnessPort,
    BudgetScope,
    EventCallback,
    InteractionCallback,
    JustToolProviderPort,
    StoragePort,
    WorktreePort,
    is_transient_connection_error,
)
from app.bootstrap.config import WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    telemetry_context,
    wintermute_metrics,
)
from app.domain.cost import TokenUsage
from app.domain.dag import (
    DagValidationError,
    compute_blocked_downstream,
    compute_ready_nodes,
    normalize_file_scope,
    normalize_package_target,
    parse_dirty_paths_from_diff,
    validate_dag,
)
from app.domain.models import (
    HALT_STOP_REASONS,
    AgentRole,
    Attachment,
    DagNode,
    DagNodeStatus,
    SessionPullRequest,
    SessionSummary,
    SubagentRun,
    Task,
    TaskEvent,
    TaskMessage,
    TaskStatus,
    WorkUnit,
    WorkUnitStatus,
    default_branch_name,
    new_conversation_id,
    new_id,
    utcnow_iso,
)
from app.domain.text_compaction import compact_command_output


class OpenPullRequestsError(ValueError):
    """Raised when attempting to delete a session that still has open pull requests."""


class ApprovalError(RuntimeError):
    """Raised when approving, pushing, or creating PRs for session changes fails."""


PLAN_QA_PREFIX = "[PLAN Q&A"
PLAN_QA_INSTRUCTION_PREFIX = (
    "[PLAN Q&A — The user is asking a follow-up question about the current plan in chat. "
    "Answer concisely in chat. Do NOT modify the plan, do NOT dispatch WorkUnits, "
    "and do NOT approve the plan. Keep the existing plan active for review.]\n\n"
)


_PLAN_OPTION_PREFIX_RE = re.compile(
    r"^(?:\(\s*recommended\s*\)\s*|\[recommended\]\s*)+", re.IGNORECASE
)


def _is_explicit_plan_approval(text: str) -> bool:
    norm = " ".join((text or "").strip().lower().split())
    norm = _PLAN_OPTION_PREFIX_RE.sub("", norm).strip()
    if not norm or "revise" in norm or norm.startswith(PLAN_QA_PREFIX.lower()):
        return False
    if norm.startswith("approve"):
        return True
    return norm in {"yes", "lgtm", "proceed", "go ahead", "looks good"}


def _is_plan_approval_questions(questions: Sequence[dict[str, Any]]) -> bool:
    for q in questions:
        if not isinstance(q, dict):
            continue
        opts = q.get("options") or ()
        opt_texts = [
            str(o.get("text") or o.get("id") or "").strip().lower()
            for o in opts
            if isinstance(o, dict)
        ]
        if any("approve" in t for t in opt_texts) and any("revise" in t for t in opt_texts):
            return True
    return False


_KNOWN_DOMAINS: tuple[str, ...] = (
    "packages",
    "straylight",
    "installer",
    "fstools",
    "wintermute",
    "docs",
)

_PACKAGE_HINT_RE = re.compile(
    r"\b(?:package|pkg|upgrade|bump|fix|build|cve(?:\s+in)?)\s+([a-z0-9][a-z0-9._+-]{1,40})\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "in",
        "for",
        "on",
        "to",
        "of",
        "and",
        "or",
        "with",
        "from",
        "all",
        "this",
        "that",
        "build",
        "package",
        "packages",
        "group",
        "groups",
        "list",
        "tree",
        "manifest",
        "manifests",
        "updates",
        "version",
        "versions",
        "issue",
        "error",
        "bug",
        "code",
        "repo",
        "repos",
    }
)


@dataclass(slots=True)
class RequestRoute:
    """Routing decision for a user prompt."""

    is_fast_path: bool
    domain: str
    target: str | None
    pipeline_template: str
    complexity: str
    skills: list[str] = field(default_factory=list)
    sub_domains: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SessionRunResult:
    """Aggregated outcome of executing a prompt in single-agent mode."""

    task: Task
    work_units: list[WorkUnit]
    route: RequestRoute
    completed: bool
    summary: str
    total_usd: float
    total_tokens: int
    stage_history: list[str] = field(default_factory=list)


_READ_ONLY_QUERY_PREFIXES = (
    "check what ",
    "check which ",
    "check if ",
    "check whether ",
    "what ",
    "which ",
    "why ",
    "where ",
    "who ",
    "can ",
    "does ",
    "do ",
    "is ",
    "are ",
    "tell me ",
    "describe ",
    "compare ",
    "find ",
    "list ",
    "show ",
    "inspect ",
    "explain ",
    "how ",
    "summarize ",
)
_MUTATION_VERBS_RE = re.compile(
    r"\b(?:fix|patch|edit|create|add|remove|delete|write|refactor|implement|bump|upgrade|update|build|cve)\b"
)


_FAST_PATH_PREFIX_RE = re.compile(r"^\s*fast[-_]path\s*:\s*", re.IGNORECASE)


def _strip_fast_path_prefix(prompt: str) -> tuple[str, bool]:
    """Extract opt-in `fast_path:` prompt prefix if present."""
    match = _FAST_PATH_PREFIX_RE.match(prompt)
    if not match:
        return prompt.strip(), False
    stripped = prompt[match.end() :].strip()
    return stripped or prompt.strip(), True


def _is_read_only_query(lowered: str) -> bool:
    """Detect clearly read-only inspection queries so they skip file-edit stop gates."""
    stripped = lowered.strip()
    if not (
        any(stripped.startswith(prefix) for prefix in _READ_ONLY_QUERY_PREFIXES)
        or stripped.endswith("?")
    ):
        return False
    return not bool(_MUTATION_VERBS_RE.search(stripped))


def _infer_skills_from_prompt(lowered: str) -> list[str]:
    inferred: list[str] = []
    if any(tok in lowered for tok in ("cve", "advisory", "vulnerability", "security")):
        inferred.append("cve-remediation")
    if any(tok in lowered for tok in ("upgrade", "bump", "outdated", "latest version")):
        inferred.append("packages-upgrade")
    if any(tok in lowered for tok in ("housekeeping", "dead code", "cleanup", "tidy")):
        inferred.append("housekeeping")
    if "audit" in lowered and "cve" not in lowered:
        inferred.append("packages-audit")
    return inferred


def _detect_domains(lowered: str) -> list[str]:
    found: list[str] = []
    for dom in _KNOWN_DOMAINS:
        if re.search(rf"\b{re.escape(dom)}\b", lowered):
            found.append(dom)
    if "packages" not in found and any(
        tok in lowered
        for tok in ("package.manifest", "package.justfile", "pkg::", "cve", "upgrade ")
    ):
        found.append("packages")
    if "docs" not in found and any(
        tok in lowered for tok in ("readme", "documentation", "guide", "docs/", "flip")
    ):
        found.append("docs")
    return found


def normalize_work_unit_target(domain: str, target: str | None) -> str | None:
    """Normalize package targets (e.g. `packages/zlib/package.manifest` -> `zlib`)."""
    if target is None:
        return None
    cleaned = target.strip().strip("/")
    if not cleaned:
        return None
    if domain == "packages" and "://" not in cleaned and not cleaned.startswith("-"):
        return normalize_package_target(cleaned)
    return cleaned or None


def _scope_lock_key(domain: str, target: str | None) -> tuple[str, str]:
    """Return a concurrency lock key so parallel dispatches never mutate overlapping scopes."""
    clean_domain = (domain or "").strip()
    if clean_domain == "packages":
        norm_target = normalize_work_unit_target("packages", target)
        if norm_target:
            return ("packages", norm_target)
    return (clean_domain or "general", "*")


def _format_in_turn_wu_result(
    wu: WorkUnit,
    *,
    completed: bool,
    stage_history: Sequence[str],
    wt_status: str = "",
) -> str:
    """Format a concise, structured outcome for an in-turn WorkUnit execution."""
    label = f"{wu.domain}/{wu.target}" if wu.target else wu.domain
    stages = " -> ".join(stage_history) if stage_history else "-"
    parts = [
        f"WorkUnit {wu.id} ({label}) finished: status={wu.status}, completed={completed}",
        f"Stages: {stages}",
    ]
    if wu.commit_sha:
        parts.append(f"Commit: {wu.commit_sha}")
    if wu.summary:
        parts.append(f"Summary: {wu.summary}")
    if wt_status:
        parts.append(f"Worktree Git Status: {wt_status}")
    return "\n".join(parts)


_BLOCKED_NOOP_STAGES = frozenset(
    {
        "sandbox_build",
        "troubleshoot_build",
        "reverify_after_review",
        "validate_green",
        "validate_refactor",
        "validate_1",
        "validate_2",
    }
)


_parse_dirty_paths_from_diff = parse_dirty_paths_from_diff


def _dirty_files_for_work_unit(diff_text: str, work_unit: WorkUnit) -> list[str]:
    """Return uncommitted file paths in `work_unit.domain` relevant to `work_unit`."""
    parsed = _parse_dirty_paths_from_diff(diff_text)
    repo_paths = parsed.get(work_unit.domain, [])
    if not repo_paths:
        return []
    if work_unit.domain == "packages" and work_unit.target:
        pkg = normalize_work_unit_target("packages", work_unit.target)
        if pkg:
            return [p for p in repo_paths if p == pkg or p.startswith(f"{pkg}/")]
    return repo_paths


def _superseded_work_unit_ids(work_units: Sequence[WorkUnit]) -> set[str]:
    """Return IDs of non-COMPLETED WorkUnits superseded by a COMPLETED WorkUnit."""
    completed_dag_node_ids = {
        w.dag_node_id
        for w in work_units
        if w.dag_node_id and w.status == "COMPLETED"
    }
    replaced_by_completed_ids = {
        w.replaces_work_unit_id
        for w in work_units
        if w.replaces_work_unit_id and w.status == "COMPLETED"
    }
    completed_keys = {
        (w.domain, normalize_work_unit_target(w.domain, w.target))
        for w in work_units
        if w.status == "COMPLETED"
    }
    superseded: set[str] = set()
    for wu in work_units:
        if wu.status == "COMPLETED":
            continue
        if wu.id in replaced_by_completed_ids:
            superseded.add(wu.id)
            continue
        if wu.dag_node_id and wu.dag_node_id in completed_dag_node_ids:
            superseded.add(wu.id)
            continue
        key = (wu.domain, normalize_work_unit_target(wu.domain, wu.target))
        if wu.status == "ESCALATED" and key in completed_keys:
            superseded.add(wu.id)
    return superseded


def _unresolved_work_units(work_units: Sequence[WorkUnit]) -> list[WorkUnit]:
    """Return non-COMPLETED WorkUnits not superseded by a COMPLETED unit for the same DAG node or (domain, target)."""
    superseded = _superseded_work_unit_ids(work_units)
    return [
        wu
        for wu in work_units
        if wu.status != "COMPLETED" and wu.id not in superseded
    ]


def _effective_work_unit_outcomes(work_units: Sequence[WorkUnit]) -> list[PipelineRunResult]:
    """Build PipelineRunResult entries excluding non-COMPLETED units already superseded by COMPLETED work."""
    superseded = _superseded_work_unit_ids(work_units)
    return [
        PipelineRunResult(
            completed=(w.status == "COMPLETED"),
            work_unit=w,
            escalated_to_tech_lead=(w.status == "ESCALATED"),
        )
        for w in work_units
        if w.status == "COMPLETED" or w.id not in superseded
    ]


def _incomplete_dag_nodes(
    dag_nodes: Sequence[DagNode],
    work_units: Sequence[WorkUnit],
) -> list[DagNode]:
    """Return all DagNodes that do not yet have a COMPLETED WorkUnit."""
    completed_node_ids = {
        wu.dag_node_id
        for wu in work_units
        if wu.dag_node_id and wu.status == "COMPLETED"
    }
    return [node for node in dag_nodes if node.id not in completed_node_ids]


def _non_push_git_blockers(git_check: dict[str, Any]) -> list[str]:
    """Return git blockers excluding unpushed-commit notices (push happens on approval)."""
    return [
        str(b)
        for b in (git_check.get("blockers") or [])
        if "unpushed commit(s)" not in str(b)
    ]


def _find_pending_approval_repos(
    git_check: dict[str, Any],
    prs: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (repos_with_commits, repos_awaiting_review_approval)."""
    repos_with_commits = [
        dict(r)
        for r in (git_check.get("repos") or [])
        if isinstance(r, dict) and r.get("commits")
    ]
    unpushed_repo_names = {
        str(name)
        for name in (git_check.get("unpushed_repos") or [])
    }
    approved_pr_repos = {
        str(p.get("repo") or "")
        for p in prs
        if isinstance(p, dict)
        and p.get("url")
        and str(p.get("state") or "open").lower() in {"open", "merged"}
    }
    pending = [
        r
        for r in repos_with_commits
        if str(r.get("repo") or "") in unpushed_repo_names
        or str(r.get("repo") or "") not in approved_pr_repos
    ]
    return repos_with_commits, pending


def _parse_report_bullets(raw: str) -> list[str]:
    items: list[str] = []
    for line in (raw or "").splitlines():
        cleaned = line.strip().lstrip("-*•").strip()
        if cleaned:
            items.append(cleaned)
    return items


def format_work_unit_ledger(
    work_units: Sequence[WorkUnit], *, worktree_status: str = ""
) -> str:
    """Render a concise markdown status table and rollup for all WorkUnits in a session."""
    if not work_units:
        base = "No WorkUnits recorded in this session."
        return f"{base}\n**Worktree Git Status:** {worktree_status}" if worktree_status else base
    counts: dict[str, int] = {}
    rows: list[str] = [
        "### WorkUnit Status Ledger",
        "| ID | Target | Status | Stage | Commit | Outcome |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for wu in work_units:
        status = wu.status or "PENDING"
        counts[status] = counts.get(status, 0) + 1
        norm_target = normalize_work_unit_target(wu.domain, wu.target) or wu.target
        target_label = f"{wu.domain}/{norm_target}" if norm_target else wu.domain
        stage_label = wu.current_stage_name or "-"
        commit_label = (wu.commit_sha[:7] if wu.commit_sha else "no-op") if status == "COMPLETED" else "-"
        first_line = ""
        if wu.summary:
            lines = [ln.strip() for ln in wu.summary.splitlines() if ln.strip()]
            first_line = " ".join(lines[:2]).replace("|", "\\|")[:110]
        rows.append(
            f"| `{wu.id}` | `{target_label}` | **{status}** | `{stage_label}` | `{commit_label}` | {first_line or '-'} |"
        )
    rollup_parts = [f"{k}: {v}" for k, v in sorted(counts.items())]
    header_meta = f"**Rollup ({len(work_units)} total):** " + ", ".join(rollup_parts)
    if worktree_status:
        header_meta = f"{header_meta}\n**Worktree Git Status:** {worktree_status}"
    rows.insert(1, f"{header_meta}\n")
    return "\n".join(rows)


def _empty_git_check() -> dict[str, Any]:
    return {
        "ok": True,
        "has_changes": False,
        "dirty_repos": [],
        "unpushed_repos": [],
        "repos": [],
        "blockers": [],
    }


def _collect_incomplete_blockers(
    incomplete_nodes: Sequence[DagNode],
    all_work_units: Sequence[WorkUnit],
    *,
    require_non_completed_wu: bool = False,
) -> list[str]:
    blockers: list[str] = [
        f"DAG node '{node.node_key}' ({node.domain}/{node.target or 'general'}) is {node.status}"
        for node in incomplete_nodes
    ]
    incomplete_node_ids = {n.id for n in incomplete_nodes}
    for wu in _unresolved_work_units(all_work_units):
        if wu.dag_node_id and wu.dag_node_id in incomplete_node_ids:
            continue
        if require_non_completed_wu and wu.status == "COMPLETED":
            continue
        blockers.append(
            f"WorkUnit {wu.id} ({wu.domain}/{wu.target or 'general'}) is {wu.status}"
        )
    return blockers


def _infer_target(prompt: str, domain: str) -> str | None:
    if domain not in _KNOWN_DOMAINS:
        return None
    match = _PACKAGE_HINT_RE.search(prompt)
    if match:
        candidate = match.group(1).strip(".,:;\"'`")
        if candidate.lower() not in _STOPWORDS and candidate.lower() not in _KNOWN_DOMAINS:
            return candidate
    return None


_AUTH_STATUS_RE = re.compile(
    r"\b(?:http\s*(?:status)?|status(?:\s+code)?)\s*[:=]?\s*(?:401|403)\b"
    r"|\b(?:401\s+unauthorized|403\s+forbidden)\b",
    re.IGNORECASE,
)


def _format_execution_error(exc: Exception) -> str:
    msg = str(exc).strip() or type(exc).__name__
    header = msg.split("Harness stderr:", 1)[0].lower()
    lowered = msg.lower()
    is_auth_error = (
        any(
            tok in lowered
            for tok in (
                "gemini_api_key",
                "api_key_invalid",
                "invalid_api_key",
                "unauthenticated",
                "permission_denied",
            )
        )
        or any(tok in header for tok in ("api key", "unauthorized", "401", "403"))
        or bool(_AUTH_STATUS_RE.search(msg))
    )
    if is_auth_error:
        return (
            f"{msg}\n\n"
            "Hint: Set a valid GEMINI_API_KEY in `.env` (see `.env-example`) or export it in your shell, "
            "or configure a local model in `wintermute.toml`."
        )
    return f"{type(exc).__name__}: {msg}"


class SessionRunnerService:
    """Routes prompts via Fast-Path or Swarm-Path and drives stage-gate execution."""

    def __init__(
        self,
        *,
        config: WintermuteConfig,
        storage: StoragePort,
        cost_controller: CostController,
        harness: AgentHarnessPort,
        just_tools: JustToolProviderPort,
        pipeline_engine: WorkUnitPipelineEngine,
        worktree: WorktreePort | None = None,
    ) -> None:
        self._config = config
        self._storage = storage
        self._cost_controller = cost_controller
        self._harness = harness
        self._just_tools = just_tools
        self._pipeline_engine = pipeline_engine
        self._worktree = worktree or pipeline_engine.worktree

    def _resolve_effective_template_name(
        self,
        template_name: str,
        *,
        explicit_template: str | None = None,
        complexity: str = "simple",
    ) -> str:
        if (
            not explicit_template
            and template_name == "tdd_coding"
            and complexity == "simple"
            and "standard_change" in self._config.pipeline.templates
        ):
            return "standard_change"
        return template_name

    async def _set_dag_node_pending(self, dag_node_id: str, active_wu_id: str) -> None:
        node = await self._storage.get_dag_node(dag_node_id)
        if node is not None:
            node.active_work_unit_id = active_wu_id
            node.status = DagNodeStatus.PENDING
            node.updated_at = utcnow_iso()
            await self._storage.upsert_dag_node(node)

    async def _resolve_target_work_unit(
        self,
        task_id: str,
        work_unit_id: str,
        *,
        default_work_unit: WorkUnit | None,
        restrict_to_default: bool,
        action_label: str,
        empty_message: str,
    ) -> tuple[WorkUnit | None, str | None]:
        target_wu: WorkUnit | None = None
        clean_id = work_unit_id.strip()
        if clean_id:
            target_wu = await self._storage.get_work_unit(clean_id)
            if target_wu is None:
                all_wus = await self._storage.list_work_units(task_id)
                target_wu = next(
                    (
                        w
                        for w in all_wus
                        if w.id == clean_id
                        or w.target == clean_id
                        or w.target == normalize_work_unit_target(w.domain, clean_id)
                    ),
                    None,
                )
            if target_wu is None:
                return None, f"WorkUnit '{clean_id}' not found."
        else:
            target_wu = default_work_unit
            if target_wu is None:
                all_wus = await self._storage.list_work_units(task_id)
                target_wu = next(
                    (w for w in reversed(all_wus) if w.status != "COMPLETED"),
                    all_wus[-1] if all_wus else None,
                )
        if target_wu is None:
            return None, empty_message
        if (
            restrict_to_default
            and default_work_unit is not None
            and target_wu.id != default_work_unit.id
        ):
            return None, (
                f"Refusing to {action_label} '{target_wu.id}' during escalation of "
                f"'{default_work_unit.id}'."
            )
        return target_wu, None

    def classify_request(
        self,
        prompt: str,
        *,
        domain: str | None = None,
        target: str | None = None,
        pipeline_template: str | None = None,
        complexity: str | None = None,
        skills: Sequence[str] | None = None,
        fast_path: bool = False,
    ) -> RequestRoute:
        """Infer domain, skills, pipeline template, complexity, and opt-in Fast-Path vs Tech Lead."""
        clean_prompt, has_fast_path_prefix = _strip_fast_path_prefix(prompt)
        lowered = clean_prompt.lower()
        resolved_skills: list[str] = [s.strip() for s in (skills or ()) if s.strip()]
        if not resolved_skills:
            resolved_skills = _infer_skills_from_prompt(lowered)

        detected_domains = _detect_domains(lowered)
        if domain and domain not in detected_domains:
            detected_domains.insert(0, domain)

        has_pkg_skill = any(
            s.startswith("packages-") or s == "cve-remediation"
            for s in resolved_skills
        )
        inferred_domain = "packages" if has_pkg_skill else None
        resolved_domain = (
            domain
            or inferred_domain
            or (detected_domains[0] if detected_domains else "wintermute")
        )
        sub_domains = detected_domains or [resolved_domain]

        inferred_template: str | None = pipeline_template
        if not inferred_template and (
            (("audit" in lowered or "packages-audit" in resolved_skills) and "cve" not in lowered)
            or _is_read_only_query(lowered)
        ):
            inferred_template = "investigation_audit"
        resolved_tpl = self._config.resolve_template_for_domain(
            resolved_domain, override=inferred_template
        )

        if complexity in {"simple", "complex"}:
            resolved_complexity = complexity
        elif len(sub_domains) > 1 or any(
            tok in lowered for tok in ("refactor", "architect", "rewrite", "multi-repo", "swarm")
        ):
            resolved_complexity = "complex"
        else:
            resolved_complexity = "simple"

        # Use single-edit `standard_change` instead of two-stage `tdd_coding` for simple code fixes
        # unless an explicit pipeline_template was requested, avoiding unnecessary write_tests -> implement splits.
        resolved_tpl_name = self._resolve_effective_template_name(
            resolved_tpl.name,
            explicit_template=inferred_template,
            complexity=resolved_complexity,
        )
        resolved_tpl = self._config.pipeline.templates[resolved_tpl_name]

        resolved_target = normalize_work_unit_target(
            resolved_domain, target or _infer_target(clean_prompt, resolved_domain)
        )
        is_fast_path = bool(fast_path or has_fast_path_prefix)

        return RequestRoute(
            is_fast_path=is_fast_path,
            domain=resolved_domain,
            target=resolved_target,
            pipeline_template=resolved_tpl.name,
            complexity=resolved_complexity,
            skills=resolved_skills,
            sub_domains=sub_domains,
        )

    async def execute_prompt(
        self,
        prompt: str,
        *,
        task_id: str | None = None,
        domain: str | None = None,
        target: str | None = None,
        pipeline_template: str | None = None,
        complexity: str | None = None,
        skills: Sequence[str] | None = None,
        fast_path: bool = False,
        mode: str | None = None,
        review_gate: bool | None = None,
        plan_mode: bool | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
        record_user_message: bool = True,
    ) -> SessionRunResult:
        """Execute a new turn within a session Task or resume an existing task."""
        if model_override and model_override not in self._config.models:
            raise KeyError(
                f"Unknown model alias '{model_override}'. Available: {', '.join(self._config.models)}"
            )

        effective_prompt, _ = _strip_fast_path_prefix(prompt)
        llm_turn_prompt = (
            effective_prompt
            if effective_prompt.strip()
            else (
                "Please inspect the attached screenshot(s) and respond accordingly."
                if attachments
                else effective_prompt
            )
        )
        route = self.classify_request(
            prompt,
            domain=domain,
            target=target,
            pipeline_template=pipeline_template,
            complexity=complexity,
            skills=skills,
            fast_path=fast_path,
        )

        is_follow_up = False
        if task_id:
            task = await self._storage.get_task(task_id)
            if task is None:
                raise KeyError(f"Session '{task_id}' not found")
            prior_wus = await self._storage.list_work_units(task.id)
            prior_msgs = await self._storage.list_task_messages(task.id)
            has_prior_turn = (
                bool(prior_wus)
                or bool(task.review_summary)
                or bool(task.completion_report)
                or bool(task.plan_markdown)
                or any(m.sender != "user" for m in prior_msgs)
                or sum(1 for m in prior_msgs if m.sender == "user") > 1
                or (bool(effective_prompt) and effective_prompt != task.prompt)
                or bool(attachments and prior_msgs)
            )
            is_follow_up = has_prior_turn
            if (
                effective_prompt
                and effective_prompt != task.prompt
                and not effective_prompt.lstrip().startswith(PLAN_QA_PREFIX)
            ):
                task.prompt = f"{task.prompt}\n\nFollow-up: {effective_prompt}"
            if mode in {"single", "multi", "ask"}:
                task.mode = mode
            if review_gate is not None:
                task.review_gate = bool(review_gate)
            if plan_mode is not None:
                task.plan_mode = bool(plan_mode) and task.mode != "ask"
            if (
                not task.conversation_id
                or len(task.conversation_id) < 32
                or "_" in task.conversation_id
            ):
                task.conversation_id = new_conversation_id()
            task.status = TaskStatus.RUNNING
            task.error_message = None
            task.updated_at = utcnow_iso()
            await self._storage.upsert_task(task)
        else:
            resolved_mode = mode if mode in {"single", "multi", "ask"} else "single"
            first_line = effective_prompt.splitlines()[0][:100] if effective_prompt.strip() else ""
            default_title = "Screenshot attachment" if attachments else "Wintermute Session"
            task = Task(
                id=new_id("session"),
                title=first_line or default_title,
                prompt=effective_prompt,
                status=TaskStatus.RUNNING,
                mode=resolved_mode,
                domain=route.domain,
                target=route.target,
                pipeline_template=route.pipeline_template,
                conversation_id=new_conversation_id(),
                review_gate=bool(review_gate) if review_gate is not None else False,
                plan_mode=bool(plan_mode) and resolved_mode != "ask",
                touched_repos=(
                    [route.domain] if route.domain in self._config.workspace.sub_repos else []
                ),
            )
            await self._storage.upsert_task(task)

        if record_user_message and effective_prompt.strip():
            existing_msgs = await self._storage.list_task_messages(task.id)
            if not (
                existing_msgs
                and existing_msgs[-1].sender == "user"
                and existing_msgs[-1].content.strip() == effective_prompt.strip()
            ):
                await self._storage.append_task_message(
                    TaskMessage(
                        id=new_id("msg"),
                        task_id=task.id,
                        sender="user",
                        content=effective_prompt,
                    )
                )

        wrapped_interaction = self._wrap_interaction(
            task,
            interaction_callback=interaction_callback,
            event_callback=event_callback,
        )

        mode_label = (
            "ask"
            if task.mode == "ask"
            else ("fast_path" if (route.is_fast_path and not task.plan_mode) else "swarm")
        )
        tracer = get_tracer()
        with telemetry_context(session_id=task.id), tracer.start_as_current_span("wintermute.session.turn") as span:
            span.set_attribute("wintermute.task_id", task.id)
            span.set_attribute("wintermute.mode", mode_label)
            span.set_attribute("wintermute.domain", route.domain)
            if route.target:
                span.set_attribute("wintermute.target", route.target)
            span.set_attribute("wintermute.pipeline", route.pipeline_template)
            span.set_attribute("wintermute.complexity", route.complexity)
            span.set_attribute("wintermute.is_follow_up", is_follow_up)
            if route.skills:
                span.set_attribute("wintermute.skills", ",".join(route.skills))
            t0 = time.perf_counter()
            try:
                if task.mode == "ask":
                    work_units, stage_history, completed, summary = await self._execute_ask_path(
                        task,
                        route,
                        event_callback,
                        turn_prompt=llm_turn_prompt,
                        is_follow_up=is_follow_up,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        interaction_callback=wrapped_interaction,
                        attachments=attachments,
                    )
                elif route.is_fast_path and not task.plan_mode:
                    work_units, stage_history, completed, summary = await self._execute_fast_path(
                        task,
                        route,
                        event_callback,
                        turn_prompt=llm_turn_prompt,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        interaction_callback=wrapped_interaction,
                        attachments=attachments,
                    )
                else:
                    work_units, stage_history, completed, summary = await self._execute_swarm_path(
                        task,
                        route,
                        event_callback,
                        turn_prompt=llm_turn_prompt,
                        is_follow_up=is_follow_up,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        interaction_callback=wrapped_interaction,
                        attachments=attachments,
                    )
            except asyncio.CancelledError:
                span.set_attribute("wintermute.task.status", task.status.value)
                raise
            except Exception as exc:
                if (
                    task.status == TaskStatus.WAITING_FOR_INPUT
                    and is_transient_connection_error(exc)
                ):
                    # Preserve WAITING_FOR_INPUT & pending_question across idle WebSocket drops
                    # so scheduler.answer_interaction() resumes seamlessly when the user replies.
                    task.error_message = None
                    task.updated_at = utcnow_iso()
                    await self._storage.upsert_task(task)
                    await self._storage.append_event(
                        TaskEvent(
                            id=new_id("evt"),
                            task_id=task.id,
                            source="session_runner",
                            event_type="CONNECTION_INTERRUPTED",
                            content=(
                                "Stream connection closed while waiting for user input; "
                                "session remains WAITING_FOR_INPUT and will resume on reply."
                            ),
                            metadata={"error_type": type(exc).__name__},
                        )
                    )
                    if event_callback is not None:
                        event_callback(
                            "CONNECTION_INTERRUPTED",
                            {"waiting_for_input": True, "error_type": type(exc).__name__},
                        )
                    work_units_now = await self._storage.list_work_units(task.id)
                    res = await self._build_run_result(
                        task,
                        route=route,
                        work_units=work_units_now,
                        stage_history=[],
                        completed=True,
                        summary="Waiting for user input (stream interrupted; reply to resume).",
                    )
                    span.set_attribute("wintermute.task.status", res.task.status.value)
                    wintermute_metrics.record_task(
                        status=res.task.status.value,
                        mode=mode_label,
                        domain=route.domain,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    return res
                record_span_exception(span, exc)
                res = await self._handle_execution_failure(
                    task, route, exc, event_callback=event_callback
                )
                wintermute_metrics.record_task(
                    status=res.task.status.value,
                    mode=mode_label,
                    domain=route.domain,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return res

            res = await self._build_run_result(
                task,
                route=route,
                work_units=work_units,
                stage_history=stage_history,
                completed=completed,
                summary=summary,
            )
            span.set_attribute("wintermute.task.status", res.task.status.value)
            span.set_attribute("wintermute.cost.usd", res.total_usd)
            span.set_attribute("gen_ai.usage.total_tokens", res.total_tokens)
            wintermute_metrics.record_task(
                status=res.task.status.value,
                mode=mode_label,
                domain=route.domain,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return res

    def _wrap_interaction(
        self,
        task: Task,
        *,
        interaction_callback: InteractionCallback | None,
        event_callback: EventCallback | None,
    ) -> InteractionCallback | None:
        if interaction_callback is None:
            return None

        async def _wrapped(questions: list[dict[str, Any]]) -> list[str]:
            summary_q = "; ".join(
                str(q.get("question", "")).strip() for q in questions if q.get("question")
            )[:500]
            task.status = TaskStatus.WAITING_FOR_INPUT
            task.pending_question = summary_q or None
            task.updated_at = utcnow_iso()
            await self._storage.upsert_task(task)
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="session_runner",
                    event_type="TASK_WAITING_FOR_INPUT",
                    content=summary_q or "Agent requested user input.",
                    metadata={"questions": questions},
                )
            )
            if event_callback is not None:
                event_callback(
                    "TASK_WAITING_FOR_INPUT",
                    {"content": summary_q or "Agent requested user input.", "questions": questions},
                )
            try:
                answers = await interaction_callback(questions)
            except asyncio.CancelledError:
                raise
            else:
                fresh = await self._storage.get_task(task.id)
                if fresh is not None:
                    task.plan_approved = fresh.plan_approved
                    if fresh.plan_markdown is not None:
                        task.plan_markdown = fresh.plan_markdown
                task.status = TaskStatus.RUNNING
                task.pending_question = None
                task.updated_at = utcnow_iso()
                await self._storage.upsert_task(task)
                return answers

        return _wrapped

    async def _handle_execution_failure(
        self,
        task: Task,
        route: RequestRoute,
        exc: Exception,
        *,
        event_callback: EventCallback | None,
    ) -> SessionRunResult:
        formatted_error = _format_execution_error(exc)
        task.status = TaskStatus.FAILED
        task.error_message = formatted_error
        task.updated_at = utcnow_iso()
        await self._storage.upsert_task(task)
        await self._storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="session_runner",
                event_type="TASK_FAILED",
                content=formatted_error,
                metadata={"error_type": type(exc).__name__},
            )
        )
        if event_callback is not None:
            event_callback("TASK_FAILED", {"content": formatted_error})
        work_units = await self._storage.list_work_units(task.id)
        return await self._build_run_result(
            task,
            route=route,
            work_units=work_units,
            stage_history=[],
            completed=False,
            summary=formatted_error,
        )

    async def _build_run_result(
        self,
        task: Task,
        *,
        route: RequestRoute,
        work_units: list[WorkUnit],
        stage_history: list[str],
        completed: bool,
        summary: str,
        record_message: bool = True,
    ) -> SessionRunResult:
        if record_message and summary.strip():
            await self._storage.append_task_message(
                TaskMessage(
                    id=new_id("msg"),
                    task_id=task.id,
                    sender="assistant",
                    content=summary,
                )
            )
        total_usd = await self._storage.get_task_usd_spent(task.id)
        usage = await self._storage.get_task_token_usage(task.id)
        return SessionRunResult(
            task=task,
            work_units=work_units,
            route=route,
            completed=completed,
            summary=summary,
            total_usd=total_usd,
            total_tokens=usage.total_tokens,
            stage_history=stage_history,
        )

    async def resume_work_unit(
        self,
        work_unit_id: str,
        *,
        from_start: bool = False,
        prompt: str | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
    ) -> SessionRunResult:
        """Resume an incomplete WorkUnit from its current stage or retry it from stage 0."""
        if model_override and model_override not in self._config.models:
            raise KeyError(
                f"Unknown model alias '{model_override}'. Available: {', '.join(self._config.models)}"
            )

        work_unit = await self._storage.get_work_unit(work_unit_id)
        if work_unit is None:
            raise KeyError(f"WorkUnit '{work_unit_id}' not found")
        task = await self._storage.get_task(work_unit.task_id)
        if task is None:
            raise KeyError(f"Parent Session '{work_unit.task_id}' for WorkUnit '{work_unit_id}' not found")

        reset_all = from_start or work_unit.status == "COMPLETED"
        if reset_all:
            work_unit.current_stage_idx = 0
            work_unit.current_stage_name = ""
            work_unit.last_file_modified_at = 0.0
            work_unit.last_gate_passed_at = 0.0
            work_unit.commit_sha = None
        work_unit.gate_attempts = {}
        work_unit.status = "PENDING"
        work_unit.summary = ""
        if prompt and prompt.strip() and prompt.strip() not in work_unit.prompt:
            work_unit.prompt = f"{work_unit.prompt}\n\nRetry guidance: {prompt.strip()}"
        await self._storage.upsert_work_unit(work_unit)
        await self._emit_work_unit_event(
            task.id,
            work_unit,
            "WORK_UNIT_UPDATED",
            f"[{work_unit.id}] Reset to {work_unit.status}",
            event_callback=event_callback,
        )

        if (
            not task.conversation_id
            or len(task.conversation_id) < 32
            or "_" in task.conversation_id
        ):
            task.conversation_id = new_conversation_id()
        task.status = TaskStatus.RUNNING
        task.error_message = None
        task.updated_at = utcnow_iso()
        await self._storage.upsert_task(task)

        route = RequestRoute(
            is_fast_path=True,
            domain=work_unit.domain,
            target=work_unit.target,
            pipeline_template=work_unit.pipeline_template,
            complexity=work_unit.complexity,
            skills=list(work_unit.skills),
            sub_domains=[work_unit.domain],
        )
        if event_callback is not None:
            event_callback(
                "route",
                {
                    "mode": "work_unit_retry" if reset_all else "work_unit_resume",
                    "domain": work_unit.domain,
                    "pipeline_template": work_unit.pipeline_template,
                    "skills": work_unit.skills,
                },
            )

        wrapped_interaction = self._wrap_interaction(
            task,
            interaction_callback=interaction_callback,
            event_callback=event_callback,
        )
        mode_label = "work_unit_retry" if reset_all else "work_unit_resume"
        tracer = get_tracer()
        with telemetry_context(session_id=task.id), tracer.start_as_current_span("wintermute.session.turn") as span:
            span.set_attribute("wintermute.task_id", task.id)
            span.set_attribute("wintermute.work_unit_id", work_unit.id)
            span.set_attribute("wintermute.mode", mode_label)
            span.set_attribute("wintermute.domain", work_unit.domain)
            if work_unit.target:
                span.set_attribute("wintermute.target", work_unit.target)
            span.set_attribute("wintermute.pipeline", work_unit.pipeline_template)
            t0 = time.perf_counter()
            try:
                work_units, stage_history, completed, summary = await self._run_work_unit_with_recovery(
                    task,
                    work_unit,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    event_callback=event_callback,
                    interaction_callback=wrapped_interaction,
                )
            except asyncio.CancelledError:
                span.set_attribute("wintermute.task.status", task.status.value)
                raise
            except Exception as exc:
                if (
                    task.status == TaskStatus.WAITING_FOR_INPUT
                    and is_transient_connection_error(exc)
                ):
                    # Preserve WAITING_FOR_INPUT & pending_question across idle WebSocket drops
                    # so scheduler.answer_interaction() resumes seamlessly when the user replies.
                    task.error_message = None
                    task.updated_at = utcnow_iso()
                    await self._storage.upsert_task(task)
                    await self._storage.append_event(
                        TaskEvent(
                            id=new_id("evt"),
                            task_id=task.id,
                            source="session_runner",
                            event_type="CONNECTION_INTERRUPTED",
                            content=(
                                "Stream connection closed while waiting for user input; "
                                "session remains WAITING_FOR_INPUT and will resume on reply."
                            ),
                            metadata={"error_type": type(exc).__name__},
                        )
                    )
                    if event_callback is not None:
                        event_callback(
                            "CONNECTION_INTERRUPTED",
                            {"waiting_for_input": True, "error_type": type(exc).__name__},
                        )
                    work_units_now = await self._storage.list_work_units(task.id)
                    res = await self._build_run_result(
                        task,
                        route=route,
                        work_units=work_units_now,
                        stage_history=[],
                        completed=True,
                        summary="Waiting for user input (stream interrupted; reply to resume).",
                    )
                    span.set_attribute("wintermute.task.status", res.task.status.value)
                    wintermute_metrics.record_task(
                        status=res.task.status.value,
                        mode=mode_label,
                        domain=route.domain,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    return res
                record_span_exception(span, exc)
                res = await self._handle_execution_failure(
                    task, route, exc, event_callback=event_callback
                )
                wintermute_metrics.record_task(
                    status=res.task.status.value,
                    mode=mode_label,
                    domain=work_unit.domain,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return res

            res = await self._build_run_result(
                task,
                route=route,
                work_units=work_units,
                stage_history=stage_history,
                completed=completed,
                summary=summary,
            )
            span.set_attribute("wintermute.task.status", res.task.status.value)
            span.set_attribute("wintermute.cost.usd", res.total_usd)
            span.set_attribute("gen_ai.usage.total_tokens", res.total_tokens)
            wintermute_metrics.record_task(
                status=res.task.status.value,
                mode=mode_label,
                domain=work_unit.domain,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return res

    async def _execute_fast_path(
        self,
        task: Task,
        route: RequestRoute,
        event_callback: EventCallback | None,
        *,
        turn_prompt: str | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> tuple[list[WorkUnit], list[str], bool, str]:
        if event_callback:
            event_callback(
                "route",
                {
                    "mode": "fast_path",
                    "domain": route.domain,
                    "pipeline_template": route.pipeline_template,
                    "skills": route.skills,
                },
            )

        existing = await self._storage.list_work_units(task.id)
        work_unit = next(
            (wu for wu in existing if wu.status not in {"COMPLETED"}),
            None,
        )
        if work_unit is None:
            effective = turn_prompt or task.prompt
            if not effective.strip() and attachments:
                effective = "Please inspect the attached screenshot(s) and respond accordingly."
            first_line = effective.splitlines()[0][:100] if effective.strip() else ""
            work_unit = WorkUnit(
                id=new_id("wu"),
                task_id=task.id,
                title=first_line or task.title,
                domain=route.domain,
                target=route.target,
                pipeline_template=route.pipeline_template,
                complexity=route.complexity,
                skills=list(route.skills),
                prompt=effective,
            )
            await self._storage.upsert_work_unit(work_unit)
            await self._emit_work_unit_event(
                task.id,
                work_unit,
                "WORK_UNIT_DISPATCHED",
                f"[{work_unit.id}] Dispatched {work_unit.domain}/{work_unit.target or 'general'}",
                event_callback=event_callback,
            )

        return await self._run_work_unit_with_recovery(
            task,
            work_unit,
            model_override=model_override,
            use_worktree=use_worktree,
            event_callback=event_callback,
            interaction_callback=interaction_callback,
            attachments=attachments,
        )

    async def _run_work_unit_with_recovery(
        self,
        task: Task,
        work_unit: WorkUnit,
        *,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
        finalize: bool = True,
        allow_escalation: bool = True,
    ) -> tuple[list[WorkUnit], list[str], bool, str]:
        outcome = await self._pipeline_engine.execute_work_unit(
            task,
            work_unit,
            model_override=model_override,
            use_worktree=use_worktree,
            event_callback=event_callback,
            interaction_callback=interaction_callback,
            attachments=attachments,
        )
        stage_history = list(outcome.stage_history)
        work_units = [work_unit]
        final_outcomes = [outcome]

        summary = work_unit.summary or outcome.escalation_reason or "Completed."
        should_escalate = (
            allow_escalation
            and not outcome.completed
            and task.status
            not in {TaskStatus.PAUSED_BUDGET, TaskStatus.PAUSED, TaskStatus.CANCELLED}
            and (outcome.escalated_to_tech_lead or work_unit.status in {"FAILED", "ESCALATED"})
        )
        if should_escalate:
            reason = (
                outcome.escalation_reason
                or work_unit.summary
                or f"WorkUnit {work_unit.id} halted/failed at stage '{work_unit.current_stage_name}'."
            )
            lead_summary, recovery_units, resolved_noop = await self._run_orchestrator_escalation(
                task,
                work_unit,
                reason,
                model_override=model_override,
                use_worktree=use_worktree,
                interaction_callback=interaction_callback,
                event_callback=event_callback,
            )
            stage_history.append("orchestrator_escalation")
            if resolved_noop:
                final_outcomes = [
                    PipelineRunResult(
                        completed=True,
                        work_unit=work_unit,
                        escalated_to_tech_lead=False,
                        stage_history=outcome.stage_history,
                    )
                ]
                summary = work_unit.summary or lead_summary or "Completed (no changes required)."
                if recovery_units:
                    work_units.extend(recovery_units)
                    rec_outcomes, rec_summary = await self._execute_recovery_units(
                        task,
                        recovery_units,
                        stage_history=stage_history,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        event_callback=event_callback,
                        interaction_callback=interaction_callback,
                    )
                    final_outcomes.extend(rec_outcomes)
                    if rec_summary:
                        summary = f"{summary}\n{rec_summary}"
            elif recovery_units:
                work_units.extend(recovery_units)
                final_outcomes, rec_summary = await self._execute_recovery_units(
                    task,
                    recovery_units,
                    stage_history=stage_history,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    event_callback=event_callback,
                    interaction_callback=interaction_callback,
                )
                summary = rec_summary or lead_summary or reason
            else:
                summary = lead_summary or reason

        all_completed = bool(final_outcomes) and all(o.completed for o in final_outcomes)
        if work_unit.dag_node_id:
            await self._sync_dag_node_for_work_unit(
                work_units[-1],
                completed=all_completed,
            )
        if finalize:
            await self._finalize_task_status(task, final_outcomes, summary)
        return work_units, stage_history, all_completed, summary

    async def _execute_recovery_units(
        self,
        task: Task,
        recovery_units: Sequence[WorkUnit],
        *,
        stage_history: list[str],
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        allow_recovery: bool = True,
    ) -> tuple[list[PipelineRunResult], str]:
        """Run replacement WorkUnits dispatched by Tech Lead recovery (single recovery pass)."""
        return await self._execute_work_unit_batch(
            task,
            recovery_units,
            stage_history=stage_history,
            model_override=model_override,
            use_worktree=use_worktree,
            event_callback=event_callback,
            interaction_callback=interaction_callback,
            allow_recovery=False,
        )

    async def _execute_work_unit_batch(
        self,
        task: Task,
        units: Sequence[WorkUnit],
        *,
        stage_history: list[str],
        fast_path_ids: set[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        allow_recovery: bool = True,
        scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
    ) -> tuple[list[PipelineRunResult], str]:
        """Execute a batch of WorkUnits sequentially or in parallel (when task.mode == 'multi')."""
        if not units:
            return [], ""

        parallel = task.mode == "multi" and len(units) > 1
        max_sub = max(1, self._config.concurrency.max_concurrent_subagents_per_task)
        sem = asyncio.Semaphore(max_sub) if parallel else None

        async def _run_single(wu: WorkUnit) -> tuple[list[PipelineRunResult], list[str], list[str]]:
            if task.status in {
                TaskStatus.PAUSED_BUDGET,
                TaskStatus.PAUSED,
                TaskStatus.CANCELLED,
            }:
                return [], [], []
            if fast_path_ids and wu.id in fast_path_ids and event_callback is not None:
                event_callback(
                    "route",
                    {
                        "mode": "fast_path",
                        "domain": wu.domain,
                        "pipeline_template": wu.pipeline_template,
                        "skills": wu.skills,
                    },
                )
            if scope_locks is not None:
                lock = scope_locks.setdefault(
                    _scope_lock_key(wu.domain, wu.target), asyncio.Lock()
                )
                async with lock:
                    outcome = await self._pipeline_engine.execute_work_unit(
                        task,
                        wu,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        event_callback=event_callback,
                        interaction_callback=interaction_callback,
                    )
            else:
                outcome = await self._pipeline_engine.execute_work_unit(
                    task,
                    wu,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    event_callback=event_callback,
                    interaction_callback=interaction_callback,
                )
            local_history = [f"{wu.domain}:{s}" for s in outcome.stage_history]
            label = f"{wu.domain}/{wu.target}" if wu.target else wu.domain
            if outcome.completed:
                return [outcome], [f"[{label}] {wu.summary or 'Completed'}"], local_history
            if task.status == TaskStatus.PAUSED_BUDGET:
                return [outcome], [f"[{label}] Paused on budget: {outcome.escalation_reason}"], local_history
            if allow_recovery and outcome.escalated_to_tech_lead:
                lead_note, recovery_units, resolved_noop = await self._run_orchestrator_escalation(
                    task,
                    wu,
                    outcome.escalation_reason,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=interaction_callback,
                    event_callback=event_callback,
                )
                local_history.append("orchestrator_escalation")
                if resolved_noop:
                    resolved_outcome = PipelineRunResult(
                        completed=True,
                        work_unit=wu,
                        escalated_to_tech_lead=False,
                        stage_history=outcome.stage_history,
                    )
                    noop_msg = f"[{label}] {wu.summary or lead_note or 'Completed (no changes required)'}"
                    if recovery_units:
                        rec_outcomes, rec_summary = await self._execute_recovery_units(
                            task,
                            recovery_units,
                            stage_history=local_history,
                            model_override=model_override,
                            use_worktree=use_worktree,
                            event_callback=event_callback,
                            interaction_callback=interaction_callback,
                        )
                        combined_msgs = [noop_msg]
                        if rec_summary:
                            combined_msgs.append(rec_summary)
                        return [resolved_outcome, *rec_outcomes], combined_msgs, local_history
                    return (
                        [resolved_outcome],
                        [noop_msg],
                        local_history,
                    )
                if recovery_units:
                    rec_outcomes, rec_summary = await self._execute_recovery_units(
                        task,
                        recovery_units,
                        stage_history=local_history,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        event_callback=event_callback,
                        interaction_callback=interaction_callback,
                    )
                    return rec_outcomes, [rec_summary or lead_note], local_history
                return (
                    [outcome],
                    [f"[{label}] Escalated: {lead_note or outcome.escalation_reason}"],
                    local_history,
                )
            if not allow_recovery and not outcome.completed:
                return [outcome], [f"[{label}] Escalated: {outcome.escalation_reason}"], local_history
            return [outcome], [], local_history

        async def _guarded(wu: WorkUnit) -> tuple[list[PipelineRunResult], list[str], list[str]]:
            if sem is None:
                raise RuntimeError("Parallel execution semaphore was not initialized.")
            async with sem:
                return await _run_single(wu)

        outcomes: list[PipelineRunResult] = []
        summaries: list[str] = []
        if parallel:
            # Materialize task worktree upfront once before fanning out WorkUnits
            wt_kwargs: dict[str, Any] = {}
            if use_worktree is False:
                wt_kwargs["use_worktree"] = False
            await self._worktree.ensure_worktree(task.id, **wt_kwargs)
            batch_results = await asyncio.gather(*(_guarded(wu) for wu in units))
            for sub_outcomes, sub_summaries, sub_hist in batch_results:
                outcomes.extend(sub_outcomes)
                summaries.extend(sub_summaries)
                stage_history.extend(sub_hist)
        else:
            for wu in units:
                sub_outcomes, sub_summaries, sub_hist = await _run_single(wu)
                outcomes.extend(sub_outcomes)
                summaries.extend(sub_summaries)
                stage_history.extend(sub_hist)
                if task.status == TaskStatus.PAUSED_BUDGET:
                    break
        return outcomes, "\n".join(s for s in summaries if s)

    async def _emit_work_unit_event(
        self,
        task_id: str,
        work_unit: WorkUnit,
        event_type: str,
        content: str,
        *,
        event_callback: EventCallback | None = None,
    ) -> None:
        payload = {
            "work_unit_id": work_unit.id,
            "domain": work_unit.domain,
            "target": work_unit.target,
            "status": work_unit.status,
            "title": work_unit.title,
        }
        await self._storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task_id,
                source="session_runner",
                event_type=event_type,
                content=content,
                metadata=payload,
            )
        )
        if event_callback is not None:
            event_callback(event_type, {"content": content, **payload})

    async def _enqueue_work_unit(
        self,
        task: Task,
        *,
        domain: str,
        target: str = "",
        pipeline_template: str = "",
        complexity: str = "simple",
        skills: Sequence[str] = (),
        prompt: str = "",
        default_complexity: str = "simple",
        default_skills: Sequence[str] = (),
        default_dag_node_id: str | None = None,
        default_domain: str | None = None,
        default_target: str | None = None,
        replaces_work_unit_id: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> WorkUnit:
        normalized_target = normalize_work_unit_target(domain, target)
        eff_complexity = complexity or default_complexity
        resolved_tpl_name = self._resolve_effective_template_name(
            pipeline_template or self._config.resolve_template_for_domain(domain).name,
            explicit_template=pipeline_template,
            complexity=eff_complexity,
        )

        wu_id = new_id("wu")
        title = (
            f"{domain}: {normalized_target}"
            if normalized_target
            else f"{domain}: {task.title[:60]}"
        )
        eff_prompt = prompt or task.prompt
        eff_skills = list(skills or default_skills)

        norm_default_target = normalize_work_unit_target(
            default_domain or "", default_target
        )
        reuse_node = bool(
            default_dag_node_id
            and domain == default_domain
            and normalized_target == norm_default_target
        )
        if reuse_node and default_dag_node_id:
            dag_node_id = default_dag_node_id
            existing_wus = await self._storage.list_work_units(task.id)
            attempt = (
                max(
                    (w.attempt for w in existing_wus if w.dag_node_id == dag_node_id),
                    default=1,
                )
                + 1
            )
            kind = "replacement"
            replaces_id = replaces_work_unit_id
            await self._set_dag_node_pending(dag_node_id, wu_id)
        else:
            existing_nodes = await self._storage.list_dag_nodes(task.id)
            existing_keys = {n.node_key for n in existing_nodes}
            base_key = (
                f"{domain}_{normalized_target}"
                if normalized_target
                else f"{domain}_{len(existing_nodes) + 1}"
            )
            node_key = base_key
            suffix = 2
            while node_key in existing_keys:
                node_key = f"{base_key}_{suffix}"
                suffix += 1
            dag_node = DagNode(
                id=new_id("node"),
                task_id=task.id,
                node_key=node_key,
                title=title,
                domain=domain,
                target=normalized_target,
                file_scopes=[],
                depends_on=[],
                pipeline_template=resolved_tpl_name,
                complexity=eff_complexity,
                skills=eff_skills,
                prompt=eff_prompt,
                status=DagNodeStatus.PENDING,
                active_work_unit_id=wu_id,
            )
            await self._storage.upsert_dag_node(dag_node)
            dag_node_id = dag_node.id
            attempt = 1
            kind = "execution"
            replaces_id = None

        wu = WorkUnit(
            id=wu_id,
            task_id=task.id,
            title=title,
            domain=domain,
            target=normalized_target,
            pipeline_template=resolved_tpl_name,
            complexity=eff_complexity,
            skills=eff_skills,
            prompt=eff_prompt,
            dag_node_id=dag_node_id,
            attempt=attempt,
            kind=kind,
            replaces_work_unit_id=replaces_id,
        )
        await self._storage.upsert_work_unit(wu)
        await self._emit_work_unit_event(
            task.id,
            wu,
            "WORK_UNIT_DISPATCHED",
            f"[{wu.id}] Dispatched {domain}/{normalized_target or 'general'}",
            event_callback=event_callback,
        )
        return wu

    def _make_dispatch_collector(
        self,
        task: Task,
        queued_units: list[WorkUnit],
        *,
        default_complexity: str = "simple",
        default_skills: Sequence[str] = (),
        fast_path_ids: set[str] | None = None,
        plan_state: dict[str, bool] | None = None,
        event_callback: EventCallback | None = None,
        default_dag_node_id: str | None = None,
        default_domain: str | None = None,
        default_target: str | None = None,
        replaces_work_unit_id: str | None = None,
        in_turn: bool = False,
        scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
        executed_in_turn_ids: set[str] | None = None,
        in_turn_outcomes: list[PipelineRunResult] | None = None,
        stage_history: list[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
    ) -> Any:
        async def _on_dispatch(
            *,
            domain: str,
            target: str = "",
            pipeline_template: str = "",
            complexity: str = "simple",
            skills: list[str] | None = None,
            prompt: str = "",
            fast_path: bool = False,
        ) -> str:
            if plan_state is not None and not plan_state.get("approved", False):
                return (
                    "PLAN MODE: You must first present your implementation plan and obtain "
                    "user approval via `ask_question` before dispatching any WorkUnits."
                )
            if in_turn and task.status == TaskStatus.PAUSED_BUDGET:
                return (
                    "PAUSED_BUDGET: Task budget exceeded. Wait for the user to grant "
                    "additional budget before dispatching more WorkUnits."
                )
            wu = await self._enqueue_work_unit(
                task,
                domain=domain,
                target=target,
                pipeline_template=pipeline_template,
                complexity=complexity,
                skills=skills or (),
                prompt=prompt,
                default_complexity=default_complexity,
                default_skills=default_skills,
                default_dag_node_id=default_dag_node_id,
                default_domain=default_domain,
                default_target=default_target,
                replaces_work_unit_id=replaces_work_unit_id,
                event_callback=event_callback,
            )
            queued_units.append(wu)
            if fast_path and fast_path_ids is not None:
                fast_path_ids.add(wu.id)

            if not in_turn:
                return f"Dispatched {wu.id} ({wu.domain}/{wu.target or 'general'})."

            if fast_path and event_callback is not None:
                event_callback(
                    "route",
                    {
                        "mode": "fast_path",
                        "domain": wu.domain,
                        "pipeline_template": wu.pipeline_template,
                        "skills": wu.skills,
                    },
                )
            lock = (scope_locks if scope_locks is not None else {}).setdefault(
                _scope_lock_key(wu.domain, wu.target), asyncio.Lock()
            )
            async with lock:
                wus, hist, ok, _ = await self._run_work_unit_with_recovery(
                    task,
                    wu,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    event_callback=event_callback,
                    interaction_callback=interaction_callback,
                    finalize=False,
                    allow_escalation=False,
                )
            final_wu = wus[-1]
            await self._sync_dag_node_for_work_unit(final_wu, completed=ok)
            if executed_in_turn_ids is not None:
                executed_in_turn_ids.update(w.id for w in wus)
            if stage_history is not None:
                stage_history.extend(f"{wu.domain}:{s}" for s in hist)
            if in_turn_outcomes is not None:
                in_turn_outcomes.append(
                    PipelineRunResult(
                        completed=ok,
                        work_unit=final_wu,
                        escalated_to_tech_lead=(final_wu.status == WorkUnitStatus.ESCALATED),
                        escalation_reason=final_wu.summary if not ok else "",
                        stage_history=hist,
                    )
                )
            wt_status = await self._get_worktree_dirty_summary(task.id)
            return _format_in_turn_wu_result(
                final_wu,
                completed=ok,
                stage_history=hist,
                wt_status=wt_status,
            )

        return _on_dispatch

    def _make_batch_dispatch_callback(
        self,
        task: Task,
        queued_units: list[WorkUnit],
        *,
        default_complexity: str = "simple",
        default_skills: Sequence[str] = (),
        fast_path_ids: set[str] | None = None,
        plan_state: dict[str, bool] | None = None,
        event_callback: EventCallback | None = None,
        scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
        executed_in_turn_ids: set[str] | None = None,
        in_turn_outcomes: list[PipelineRunResult] | None = None,
        stage_history: list[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
    ) -> Any:
        async def _on_batch_dispatch(*, items: list[dict[str, Any]]) -> str:
            if plan_state is not None and not plan_state.get("approved", False):
                return (
                    "PLAN MODE: You must first present your implementation plan and obtain "
                    "user approval via `ask_question` before dispatching any WorkUnits."
                )
            if task.status == TaskStatus.PAUSED_BUDGET:
                return (
                    "PAUSED_BUDGET: Task budget exceeded. Wait for the user to grant "
                    "additional budget before dispatching more WorkUnits."
                )
            batch_units: list[WorkUnit] = []
            for item in items:
                wu = await self._enqueue_work_unit(
                    task,
                    domain=str(item.get("domain") or ""),
                    target=str(item.get("target") or ""),
                    pipeline_template=str(item.get("pipeline_template") or ""),
                    complexity=str(item.get("complexity") or ""),
                    skills=item.get("skills") or (),
                    prompt=str(item.get("prompt") or ""),
                    default_complexity=default_complexity,
                    default_skills=default_skills,
                    event_callback=event_callback,
                )
                batch_units.append(wu)
                queued_units.append(wu)
                if item.get("fast_path") and fast_path_ids is not None:
                    fast_path_ids.add(wu.id)

            local_hist: list[str] = []
            outcomes, batch_summary = await self._execute_work_unit_batch(
                task,
                batch_units,
                stage_history=local_hist,
                fast_path_ids=fast_path_ids,
                model_override=model_override,
                use_worktree=use_worktree,
                event_callback=event_callback,
                interaction_callback=interaction_callback,
                allow_recovery=False,
                scope_locks=scope_locks,
            )
            if stage_history is not None:
                stage_history.extend(local_hist)
            if executed_in_turn_ids is not None:
                executed_in_turn_ids.update(w.id for w in batch_units)
                executed_in_turn_ids.update(o.work_unit.id for o in outcomes)
            if in_turn_outcomes is not None:
                in_turn_outcomes.extend(outcomes)
            for out in outcomes:
                await self._sync_dag_node_for_work_unit(
                    out.work_unit, completed=out.completed
                )

            wt_status = await self._get_worktree_dirty_summary(task.id)
            ledger = format_work_unit_ledger(
                [o.work_unit for o in outcomes] or batch_units,
                worktree_status=wt_status,
            )
            return f"{batch_summary}\n\n{ledger}".strip()

        return _on_batch_dispatch

    def _make_submit_dag_callback(
        self,
        task: Task,
        submitted_nodes: list[DagNode],
        *,
        default_complexity: str = "simple",
        default_skills: Sequence[str] = (),
        plan_state: dict[str, bool] | None = None,
        event_callback: EventCallback | None = None,
        in_turn: bool = False,
        fast_path_ids: set[str] | None = None,
        executed_in_turn_ids: set[str] | None = None,
        in_turn_dag_node_ids: set[str] | None = None,
        in_turn_outcomes: list[PipelineRunResult] | None = None,
        stage_history: list[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
    ) -> Any:
        async def _on_submit_dag(*, nodes: list[dict[str, Any]]) -> str:
            if plan_state is not None and not plan_state.get("approved", False):
                return (
                    "PLAN MODE: You must first present your implementation plan and obtain "
                    "user approval via `ask_question` before submitting a WorkUnit DAG."
                )
            if in_turn and task.status == TaskStatus.PAUSED_BUDGET:
                return (
                    "PAUSED_BUDGET: Task budget exceeded. Wait for the user to grant "
                    "additional budget before submitting a WorkUnit DAG."
                )
            existing_nodes = await self._storage.list_dag_nodes(task.id)
            existing_by_key = {n.node_key: n for n in existing_nodes}
            new_nodes: list[DagNode] = []
            for idx, item in enumerate(nodes):
                domain = str(item.get("domain") or "").strip()
                node_key = str(item.get("node_key") or f"node_{idx + 1}").strip()
                if node_key in existing_by_key:
                    return (
                        f"Error: DAG validation failed:\n- Duplicate node_key '{node_key}' "
                        "already exists in this session."
                    )
                raw_target = str(item.get("target") or "").strip() or None
                normalized_target = normalize_work_unit_target(domain, raw_target)
                eff_complexity = str(item.get("complexity") or default_complexity or "simple").strip()
                raw_tpl = str(item.get("pipeline_template") or "").strip()
                resolved_tpl_name = self._resolve_effective_template_name(
                    raw_tpl or (self._config.resolve_template_for_domain(domain).name if domain else ""),
                    explicit_template=raw_tpl,
                    complexity=eff_complexity,
                )
                raw_scopes = list(item.get("file_scopes") or [])
                try:
                    norm_scopes = [
                        s
                        for s in (normalize_file_scope(sc, domain) for sc in raw_scopes)
                        if s
                    ]
                except ValueError as exc:
                    return f"Error: DAG validation failed:\n- Node '{node_key}': {exc}"
                title = str(item.get("title") or "").strip() or (
                    f"{domain}: {normalized_target}"
                    if normalized_target
                    else f"{domain}: {node_key}"
                )
                eff_skills = list(item.get("skills") or default_skills)
                eff_prompt = str(item.get("prompt") or "").strip() or task.prompt
                deps = [str(d).strip() for d in (item.get("depends_on") or []) if str(d).strip()]
                new_nodes.append(
                    DagNode(
                        id=new_id("node"),
                        task_id=task.id,
                        node_key=node_key,
                        title=title,
                        domain=domain,
                        target=normalized_target,
                        file_scopes=norm_scopes,
                        depends_on=deps,
                        pipeline_template=resolved_tpl_name,
                        complexity=eff_complexity,
                        skills=eff_skills,
                        prompt=eff_prompt,
                        status="PENDING",
                    )
                )

            # Validate new nodes (and combined graph if prior nodes exist)
            try:
                ordered_new = validate_dag(new_nodes)
                if existing_nodes:
                    # Only check structural/scope conflicts with still-active/pending existing nodes
                    active_existing = [
                        n for n in existing_nodes if n.status not in {"COMPLETED", "FAILED", "BLOCKED"}
                    ]
                    if active_existing:
                        validate_dag([*active_existing, *ordered_new])
            except DagValidationError as exc:
                return f"Error: {exc}"

            await self._storage.upsert_dag_nodes(ordered_new)
            submitted_nodes.extend(ordered_new)
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="session_runner",
                    event_type="DAG_SUBMITTED",
                    content=f"Submitted DAG with {len(ordered_new)} node(s): "
                    + ", ".join(n.node_key for n in ordered_new),
                    metadata={
                        "node_count": len(ordered_new),
                        "node_keys": [n.node_key for n in ordered_new],
                    },
                )
            )
            if event_callback is not None:
                event_callback(
                    "DAG_SUBMITTED",
                    {
                        "node_count": len(ordered_new),
                        "node_keys": [n.node_key for n in ordered_new],
                    },
                )
            order_str = " -> ".join(n.node_key for n in ordered_new)
            if not in_turn:
                return f"Accepted DAG with {len(ordered_new)} node(s) (topological order: {order_str})."

            local_hist: list[str] = []
            outcomes, dag_summary = await self._execute_dag_nodes(
                task,
                ordered_new,
                stage_history=local_hist,
                fast_path_ids=fast_path_ids,
                model_override=model_override,
                use_worktree=use_worktree,
                event_callback=event_callback,
                interaction_callback=interaction_callback,
                allow_recovery=False,
            )
            if stage_history is not None:
                stage_history.extend(local_hist)
            if in_turn_dag_node_ids is not None:
                in_turn_dag_node_ids.update(n.id for n in ordered_new)
            if executed_in_turn_ids is not None:
                executed_in_turn_ids.update(o.work_unit.id for o in outcomes)
            if in_turn_outcomes is not None:
                in_turn_outcomes.extend(outcomes)
            wt_status = await self._get_worktree_dirty_summary(task.id)
            ledger = format_work_unit_ledger(
                [o.work_unit for o in outcomes],
                worktree_status=wt_status,
            )
            return (
                f"Executed DAG ({len(ordered_new)} node(s), order: {order_str}):\n"
                f"{dag_summary}\n\n{ledger}"
            ).strip()

        return _on_submit_dag

    async def _get_worktree_dirty_summary(self, task_id: str) -> str:
        try:
            diff_text = await self._worktree.get_git_diff(task_id)
        except Exception:
            return ""
        parsed = _parse_dirty_paths_from_diff(diff_text)
        if not parsed:
            return "clean"
        parts: list[str] = []
        for repo, paths in sorted(parsed.items()):
            if not paths:
                continue
            if repo == "packages":
                pkgs: list[str] = []
                for p in paths:
                    top = p.split("/", 1)[0]
                    if top not in pkgs:
                        pkgs.append(top)
                preview = ", ".join(pkgs[:5])
                if len(pkgs) > 5:
                    preview += f", +{len(pkgs) - 5} more"
                parts.append(f"{len(paths)} uncommitted file(s) in packages/ ({preview})")
            else:
                parts.append(f"{len(paths)} uncommitted file(s) in {repo}/")
        return "; ".join(parts) if parts else "clean"

    def _make_status_callback(self, task_id: str) -> Any:
        async def _on_status() -> str:
            units = await self._storage.list_work_units(task_id)
            wt_status = await self._get_worktree_dirty_summary(task_id)
            return format_work_unit_ledger(units, worktree_status=wt_status)

        return _on_status

    def _make_focus_callback(
        self, task_id: str, event_callback: EventCallback | None = None
    ) -> Any:
        async def _on_focus(*, focus: str) -> str:
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task_id,
                    source="orchestrator",
                    event_type="ORCHESTRATOR_FOCUS",
                    content=focus,
                )
            )
            if event_callback is not None:
                event_callback("ORCHESTRATOR_FOCUS", {"content": focus})
            return f"Focus updated: {focus}"

        return _on_focus

    def _make_steps_callback(
        self, task_id: str, event_callback: EventCallback | None = None
    ) -> Any:
        async def _on_steps(*, steps: list[dict[str, str]]) -> str:
            active_titles = [s["title"] for s in steps if s.get("status") == "in_progress"]
            done_count = sum(1 for s in steps if s.get("status") == "done")
            summary = (
                f"{done_count}/{len(steps)} done"
                + (f" — {active_titles[0]}" if active_titles else "")
            )
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task_id,
                    source="orchestrator",
                    event_type="ORCHESTRATOR_STEPS",
                    content=summary,
                    metadata={"steps": steps},
                )
            )
            if event_callback is not None:
                event_callback(
                    "ORCHESTRATOR_STEPS",
                    {"content": summary, "steps": steps},
                )
            return f"Steps updated ({summary})."

        return _on_steps

    def _make_complete_session_callback(
        self,
        task: Task,
        *,
        report_holder: dict[str, Any],
        event_callback: EventCallback | None = None,
        create_pr_callback: Any = None,
    ) -> Any:
        del create_pr_callback  # PR creation happens on explicit user approval in the Review drawer.

        async def _on_complete(
            *,
            summary: str,
            highlights: str = "",
            follow_ups: str = "",
        ) -> str:
            clean_summary = (summary or "").strip() or "Session completed."
            parsed_highlights = _parse_report_bullets(highlights)
            report_holder["summary"] = clean_summary
            report_holder["highlights"] = parsed_highlights
            report_holder["follow_ups"] = _parse_report_bullets(follow_ups)
            git_check, push_results = await self._verify_and_push_worktree(
                task.id, auto_push=False
            )
            report_holder["git_check"] = git_check
            report_holder["push_results"] = push_results
            all_wus = await self._storage.list_work_units(task.id)
            all_dag_nodes = await self._storage.list_dag_nodes(task.id)
            incomplete_nodes = _incomplete_dag_nodes(all_dag_nodes, all_wus)
            blockers = _non_push_git_blockers(git_check)
            dirty_repos = list(git_check.get("dirty_repos") or [])
            if dirty_repos:
                action_hint = (
                    "Uncommitted changes detected in worktree "
                    f"({', '.join(str(r) for r in dirty_repos)}). "
                    "Verify and commit all changes first (e.g. via `commit_verified_work_unit` "
                    "or a recovery WorkUnit) before calling `complete_session`."
                )
                if action_hint not in blockers:
                    blockers.append(action_hint)
            blockers.extend(_collect_incomplete_blockers(incomplete_nodes, all_wus))
            if event_callback is not None:
                event_callback(
                    "COMPLETION_REPORT_SUBMITTED",
                    {
                        "summary": clean_summary[:300],
                        "git_ok": bool(git_check.get("ok", True)),
                        "blocker_count": len(blockers),
                    },
                )
            if blockers:
                return (
                    "Completion report recorded, but completion gate found blockers:\n- "
                    + "\n- ".join(blockers)
                )

            persisted_prs = await self._load_and_backfill_session_prs(
                task, extra_prs=report_holder.get("pull_requests") or ()
            )
            prs = self._merge_pr_dicts(
                [p.to_dict() for p in persisted_prs],
                report_holder.get("pull_requests") or (),
            )
            if prs:
                report_holder["pull_requests"] = prs

            repos_with_commits, pending_approval = _find_pending_approval_repos(
                git_check, prs
            )
            report_holder["modified_repos"] = [
                {
                    "repo": r.get("repo", ""),
                    "branch": r.get("branch", ""),
                    "commits": list(r["commits"]) if isinstance(r.get("commits"), (list, tuple)) else [],
                }
                for r in repos_with_commits
            ]
            report_holder["awaiting_change_approval"] = bool(pending_approval)

            branch = task.branch_name or default_branch_name(task.id)
            if pending_approval:
                repo_names = ", ".join(
                    str(r.get("repo") or "workspace") for r in pending_approval
                )
                return (
                    f"Completion report recorded. Local commits in {repo_names} on `{branch}` "
                    "are clean and ready for user review and approval in the Review drawer "
                    "(do not push or create PRs before approval)."
                )
            if prs:
                pr_links = ", ".join(pr["url"] for pr in prs if pr.get("url"))
                return f"Completion report recorded. Pull Request(s): {pr_links}"
            return "Completion report recorded. No repository changes require review."

        return _on_complete

    @staticmethod
    def _coerce_session_pull_request(
        task: Task, item: dict[str, Any]
    ) -> SessionPullRequest | None:
        from app.adapters.outbound.github_pr import parse_github_pr_url

        url = str(item.get("url") or "").strip()
        owner = str(item.get("owner") or "").strip()
        gh_repo = str(item.get("gh_repo") or "").strip()
        raw_num = item.get("number")
        try:
            number = int(raw_num) if raw_num is not None else 0
        except (TypeError, ValueError):
            number = 0
        if (not owner or not gh_repo or number <= 0) and url:
            parsed = parse_github_pr_url(url)
            if parsed is not None:
                p_owner, p_repo, p_num = parsed
                owner = owner or p_owner
                gh_repo = gh_repo or p_repo
                if number <= 0:
                    number = p_num
        if not url or not owner or not gh_repo or number <= 0:
            return None
        return SessionPullRequest(
            id=str(item.get("id") or new_id("pr")),
            task_id=task.id,
            repo=str(item.get("repo") or "").strip(),
            owner=owner,
            gh_repo=gh_repo,
            number=number,
            title=str(item.get("title") or "").strip(),
            url=url,
            branch=str(item.get("branch") or task.branch_name or default_branch_name(task.id)).strip(),
            base=str(item.get("base") or "main").strip() or "main",
            state=str(item.get("state") or "open").strip().lower() or "open",
            checks_status=str(item.get("checks_status") or "unknown").strip().lower() or "unknown",
            head_sha=str(item.get("head_sha") or "").strip(),
        )

    @staticmethod
    def _merge_pr_dicts(
        *groups: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        by_key: dict[tuple[str, str, int | str], int] = {}
        for group in groups:
            for item in group:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                owner = str(item.get("owner") or "").strip()
                gh_repo = str(item.get("gh_repo") or "").strip()
                number = item.get("number")
                key: tuple[str, str, int | str] = (
                    (owner, gh_repo, int(number))
                    if owner and gh_repo and number
                    else ("url", url, 0)
                )
                idx = by_key.get(key)
                if idx is None and key[0] != "url":
                    # Also deduplicate by URL in case an earlier entry lacked owner/gh_repo
                    for existing_idx, existing in enumerate(merged):
                        if str(existing.get("url") or "").strip() == url:
                            idx = existing_idx
                            break
                if idx is None:
                    by_key[key] = len(merged)
                    merged.append(dict(item))
                else:
                    combined = dict(merged[idx])
                    for k, v in item.items():
                        if v not in (None, "", []):
                            combined[k] = v
                    merged[idx] = combined
        return merged

    async def _load_and_backfill_session_prs(
        self,
        task: Task,
        *,
        extra_prs: Sequence[dict[str, Any]] = (),
    ) -> list[SessionPullRequest]:
        existing = await self._storage.list_session_pull_requests(task.id)
        existing_keys = {
            (pr.owner, pr.gh_repo, pr.number)
            for pr in existing
        }
        legacy_items: list[dict[str, Any]] = []
        if isinstance(task.completion_report, dict):
            legacy_items.extend(
                item
                for item in (task.completion_report.get("pull_requests") or [])
                if isinstance(item, dict)
            )
        legacy_items.extend(item for item in extra_prs if isinstance(item, dict))

        candidates: list[SessionPullRequest] = []
        for item in legacy_items:
            coerced = self._coerce_session_pull_request(task, item)
            if coerced is None:
                continue
            key = (coerced.owner, coerced.gh_repo, coerced.number)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            candidates.append(coerced)

        if candidates and await self._storage.get_task(task.id) is not None:
            for pr in candidates:
                await self._storage.upsert_session_pull_request(pr)
            return await self._storage.list_session_pull_requests(task.id)
        return existing

    def _make_create_pr_callback(
        self,
        task: Task,
        *,
        report_holder: dict[str, Any],
        event_callback: EventCallback | None = None,
    ) -> Any:
        async def _on_create_pr(
            *,
            title: str,
            body: str = "",
            base: str = "main",
            repo: str = "",
        ) -> str:
            from app.adapters.outbound.github_pr import (
                create_github_pull_request,
                parse_github_remote,
                resolve_github_token,
            )

            try:
                token = resolve_github_token()
            except RuntimeError as exc:
                return f"Cannot create pull request: {exc}"

            git_check, _ = await self._verify_and_push_worktree(
                task.id, auto_push=True
            )
            if git_check.get("blockers"):
                return (
                    "Cannot create pull request until git blockers are resolved:\n- "
                    + "\n- ".join(git_check["blockers"])
                )

            target_filter = (repo or "").strip()
            repos_with_commits = [
                r
                for r in git_check.get("repos", [])
                if r.get("commits")
                and (not target_filter or r.get("repo") == target_filter)
            ]
            if not repos_with_commits:
                return "No committed changes found on the session branch to open a pull request."

            persisted_prs = await self._load_and_backfill_session_prs(
                task, extra_prs=report_holder.get("pull_requests") or ()
            )
            created_prs = self._merge_pr_dicts(
                [p.to_dict() for p in persisted_prs],
                report_holder.get("pull_requests") or (),
            )
            seen_urls = {p.get("url") for p in created_prs if p.get("url")}
            seen_open_repos = {
                str(p.get("repo") or "")
                for p in created_prs
                if p.get("url") and str(p.get("state") or "open").lower() == "open"
            }

            wt_root = Path(task.worktree_path) if task.worktree_path else self._config.workspace.workspace_root
            task_persisted = await self._storage.get_task(task.id) is not None
            new_messages: list[str] = []
            errors: list[str] = []

            for r in repos_with_commits:
                repo_name = str(r.get("repo") or "")
                if repo_name in seen_open_repos:
                    existing_for_repo = next(
                        (
                            p
                            for p in created_prs
                            if str(p.get("repo") or "") == repo_name
                            and p.get("url")
                            and str(p.get("state") or "open").lower() == "open"
                        ),
                        None,
                    )
                    if existing_for_repo is not None:
                        new_messages.append(
                            f"Existing PR for {repo_name} (#{existing_for_repo.get('number')}): {existing_for_repo.get('url')}"
                        )
                    continue
                branch = str(r.get("branch") or task.branch_name or default_branch_name(task.id))
                repo_dir = wt_root if repo_name in ("", "workspace") else wt_root / repo_name
                proc = await asyncio.create_subprocess_exec(
                    "git",
                    "-C",
                    str(repo_dir),
                    "remote",
                    "get-url",
                    "origin",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out_b, err_b = await proc.communicate()
                if proc.returncode != 0:
                    errors.append(
                        f"{repo_name}: failed to read origin remote ({err_b.decode('utf-8', errors='replace').strip()})"
                    )
                    continue
                remote_url = out_b.decode("utf-8", errors="replace").strip()
                parsed = parse_github_remote(remote_url)
                if parsed is None:
                    errors.append(
                        f"{repo_name}: origin remote '{remote_url}' is not a GitHub URL"
                    )
                    continue
                owner, gh_repo = parsed
                resolved_base = (base or "main").strip() or "main"
                try:
                    pr = await create_github_pull_request(
                        owner=owner,
                        repo=gh_repo,
                        title=title,
                        body=body,
                        head=branch,
                        base=resolved_base,
                        token=token,
                    )
                except Exception as exc:
                    errors.append(f"{repo_name}: {exc}")
                    continue

                entry: dict[str, Any] = {
                    "repo": repo_name,
                    "owner": owner,
                    "gh_repo": gh_repo,
                    "url": pr["url"],
                    "number": pr["number"],
                    "title": pr["title"],
                    "branch": branch,
                    "base": resolved_base,
                    "state": str(pr.get("state") or "open").strip().lower() or "open",
                    "checks_status": "unknown",
                    "existing": bool(pr.get("existing")),
                }
                if task_persisted and entry["url"] and entry["number"]:
                    saved_pr = await self._storage.upsert_session_pull_request(
                        SessionPullRequest(
                            id=new_id("pr"),
                            task_id=task.id,
                            repo=repo_name,
                            owner=owner,
                            gh_repo=gh_repo,
                            number=int(entry["number"]),
                            title=str(entry["title"]),
                            url=str(entry["url"]),
                            branch=branch,
                            base=resolved_base,
                            state=entry["state"],
                            checks_status="unknown",
                            head_sha=str(pr.get("head_sha") or ""),
                        )
                    )
                    entry["id"] = saved_pr.id
                    entry["checks_status"] = saved_pr.checks_status
                    entry["head_sha"] = saved_pr.head_sha

                if entry["url"] and entry["url"] not in seen_urls:
                    created_prs.append(entry)
                    seen_urls.add(entry["url"])
                    if entry["state"] == "open":
                        seen_open_repos.add(repo_name)
                status_word = "Existing PR" if entry["existing"] else "Created PR"
                new_messages.append(
                    f"{status_word} for {repo_name} (#{entry['number']}): {entry['url']}"
                )
                if event_callback is not None:
                    event_callback("PULL_REQUEST_CREATED", entry)

            report_holder["pull_requests"] = created_prs
            if new_messages:
                promote_fn = getattr(self._worktree, "promote_built_packages", None)
                if promote_fn is not None:
                    try:
                        promo = await promote_fn(task.id)
                        promoted = promo.get("promoted") or []
                        if promoted:
                            new_messages.append(
                                f"Promoted built package(s) to host build/packages/: {', '.join(promoted)}"
                            )
                            if event_callback is not None:
                                event_callback("PACKAGES_PROMOTED", promo)
                    except Exception as exc:
                        errors.append(f"promote_built_packages: {exc}")
            if errors and not new_messages:
                return "Pull request creation failed:\n- " + "\n- ".join(errors)
            summary_lines = list(new_messages)
            if errors:
                summary_lines.append("Errors:\n- " + "\n- ".join(errors))
            return "\n".join(summary_lines)

        return _on_create_pr

    async def _verify_and_push_worktree(
        self, task_id: str, *, auto_push: bool = True
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        verify_fn = getattr(self._worktree, "verify_git_completion", None)
        push_fn = getattr(self._worktree, "push_worktree", None)
        default_check = _empty_git_check()
        if verify_fn is None:
            return default_check, []
        try:
            git_check = await verify_fn(task_id)
        except Exception:
            return default_check, []

        push_results: list[dict[str, Any]] = []
        if auto_push and push_fn is not None and git_check.get("unpushed_repos"):
            # Push repos that have commits on the session branch (skip repos with dirty uncommitted files
            # only if you want strict cleanliness, or push their committed HEAD and still report dirty blockers).
            try:
                push_results = await push_fn(task_id)
                git_check = await verify_fn(task_id)
            except Exception as exc:
                push_results = [
                    {
                        "repo": "worktree",
                        "branch": default_branch_name(task_id),
                        "remote": "origin",
                        "pushed": False,
                        "skipped": False,
                        "commits": 0,
                        "message": str(exc),
                    }
                ]
            for pr in push_results:
                if not pr.get("pushed") and not pr.get("skipped"):
                    msg = f"{pr.get('repo')}: push failed ({pr.get('message')})"
                    if msg not in git_check["blockers"]:
                        git_check["blockers"].append(msg)
                        git_check["ok"] = False
        return git_check, push_results

    async def _build_completion_report(
        self,
        task: Task,
        *,
        summary: str,
        work_units: Sequence[WorkUnit],
        git_check: dict[str, Any],
        push_results: Sequence[dict[str, Any]] = (),
        coordinator_report: dict[str, Any] | None = None,
        blockers: Sequence[str] = (),
        pull_requests: Sequence[dict[str, Any]] = (),
        awaiting_change_approval: bool | None = None,
    ) -> dict[str, Any]:
        total_usd, usage, _, per_wu_costs, _ = await self.get_task_detailed_cost_breakdown(
            task.id
        )
        # Strip any appended markdown ledger table from the narrative summary
        clean_summary = summary.split("### WorkUnit Status Ledger", 1)[0].strip()
        narrative = (
            (coordinator_report.get("summary") or "").strip()
            if coordinator_report
            else ""
        ) or clean_summary or "Session finished."

        wu_rows: list[dict[str, Any]] = []
        for wu in work_units:
            wu_usd, wu_tokens = per_wu_costs.get(wu.id, (0.0, 0))
            norm_target = normalize_work_unit_target(wu.domain, wu.target) or wu.target or ""
            first_line = ""
            if wu.summary:
                lines = [ln.strip() for ln in wu.summary.splitlines() if ln.strip()]
                first_line = " ".join(lines[:2])[:160]
            wu_rows.append(
                {
                    "id": wu.id,
                    "title": wu.title,
                    "domain": wu.domain,
                    "target": norm_target,
                    "status": wu.status or "PENDING",
                    "stage": wu.current_stage_name or "-",
                    "commit_sha": wu.commit_sha or "",
                    "short_sha": wu.commit_sha[:7] if wu.commit_sha else "",
                    "summary": first_line,
                    "usd_cost": round(wu_usd, 6),
                    "total_tokens": wu_tokens,
                }
            )

        extra_pr_dicts: list[dict[str, Any]] = [
            item for item in pull_requests if isinstance(item, dict)
        ]
        if coordinator_report and coordinator_report.get("pull_requests"):
            extra_pr_dicts.extend(
                item
                for item in coordinator_report["pull_requests"]
                if isinstance(item, dict)
            )
        persisted_prs = await self._load_and_backfill_session_prs(
            task, extra_prs=extra_pr_dicts
        )
        legacy_prs = (
            list(task.completion_report.get("pull_requests") or [])
            if isinstance(task.completion_report, dict)
            else []
        )
        prs = self._merge_pr_dicts(
            [p.to_dict() for p in persisted_prs],
            extra_pr_dicts,
            legacy_prs,
        )

        repos_with_commits, _ = _find_pending_approval_repos(git_check, prs)
        modified_repos = [
            {
                "repo": r.get("repo", ""),
                "branch": r.get("branch", ""),
                "commits": list(r["commits"]) if isinstance(r.get("commits"), (list, tuple)) else [],
            }
            for r in repos_with_commits
        ]
        resolved_change_approval = (
            bool(awaiting_change_approval)
            if awaiting_change_approval is not None
            else (task.status == TaskStatus.READY_FOR_REVIEW)
        )

        awaiting_plan_approval = bool(
            task.plan_mode
            and task.status in {TaskStatus.WAITING_FOR_INPUT, TaskStatus.BLOCKED}
            and not any(wu.status == "COMPLETED" for wu in work_units)
        )
        return {
            "generated_at": utcnow_iso(),
            "status": task.status.value,
            "plan_mode": bool(task.plan_mode),
            "awaiting_plan_approval": awaiting_plan_approval,
            "awaiting_change_approval": resolved_change_approval,
            "summary": narrative,
            "highlights": list(coordinator_report.get("highlights") or [])
            if coordinator_report
            else [],
            "follow_ups": list(coordinator_report.get("follow_ups") or [])
            if coordinator_report
            else [],
            "branch": task.branch_name or default_branch_name(task.id),
            "pull_requests": prs,
            "pr_url": str(prs[0].get("url") or "") if prs else "",
            "modified_repos": modified_repos,
            "git": git_check,
            "push_results": list(push_results),
            "work_units": wu_rows,
            "blockers": list(blockers),
            "total_usd": round(total_usd, 6),
            "total_tokens": usage.total_tokens,
        }

    async def _unblock_satisfied_downstream_nodes(self, task_id: str) -> None:
        """Reset BLOCKED downstream DAG nodes to PENDING once all upstream dependencies complete."""
        all_nodes = await self._storage.list_dag_nodes(task_id)
        if not all_nodes:
            return
        all_wus = await self._storage.list_work_units(task_id)
        completed_node_ids = {
            w.dag_node_id
            for w in all_wus
            if w.dag_node_id and w.status == "COMPLETED"
        }
        completed_keys = {
            n.node_key
            for n in all_nodes
            if n.id in completed_node_ids or n.status == DagNodeStatus.COMPLETED
        }
        for node in all_nodes:
            if node.status != DagNodeStatus.BLOCKED:
                continue
            if all(dep in completed_keys for dep in node.depends_on):
                node.status = DagNodeStatus.PENDING
                node.updated_at = utcnow_iso()
                await self._storage.upsert_dag_node(node)

    async def _sync_dag_node_for_work_unit(
        self,
        wu: WorkUnit,
        *,
        completed: bool,
    ) -> None:
        """Synchronize the DagNode owning `wu` and unblock any satisfied downstream nodes."""
        if not wu.dag_node_id:
            return
        node = await self._storage.get_dag_node(wu.dag_node_id)
        if node is None:
            return
        node.active_work_unit_id = wu.id
        if completed:
            node.status = DagNodeStatus.COMPLETED
        elif wu.status in {"FAILED", "ESCALATED"}:
            node.status = wu.status
        else:
            node.status = DagNodeStatus.FAILED
        node.updated_at = utcnow_iso()
        await self._storage.upsert_dag_node(node)
        if completed:
            await self._unblock_satisfied_downstream_nodes(wu.task_id)

    def _make_resolve_callback(
        self,
        task: Task,
        *,
        default_work_unit: WorkUnit | None = None,
        restrict_to_default: bool = False,
        resolved_units: list[WorkUnit] | None = None,
        event_callback: EventCallback | None = None,
    ) -> Any:
        async def _on_resolve(
            *,
            summary: str,
            work_unit_id: str = "",
        ) -> str:
            clean_summary = summary.strip() or "Verified up-to-date; no changes required."
            clean_id = work_unit_id.strip()
            target_wu, err_msg = await self._resolve_target_work_unit(
                task.id,
                clean_id,
                default_work_unit=default_work_unit,
                restrict_to_default=restrict_to_default,
                action_label="resolve",
                empty_message="No matching WorkUnit found to resolve.",
            )
            if (err_msg is not None or target_wu is None) and clean_id and not restrict_to_default:
                # Allow resolving a BLOCKED/PENDING DAG node (by node_key or id) whose work was
                # completed out-of-band or via another node and has no uncommitted edits.
                dag_nodes = await self._storage.list_dag_nodes(task.id)
                matched_node = next(
                    (
                        n
                        for n in dag_nodes
                        if n.node_key == clean_id or n.id == clean_id
                    ),
                    None,
                )
                if matched_node is not None and matched_node.status in {
                    DagNodeStatus.BLOCKED,
                    DagNodeStatus.PENDING,
                }:
                    if matched_node.domain in self._config.workspace.sub_repos:
                        try:
                            diff_text = await self._worktree.get_git_diff(
                                task.id, sub_repos=[matched_node.domain]
                            )
                        except Exception:
                            diff_text = ""
                        probe_wu = WorkUnit(
                            id=matched_node.id,
                            task_id=task.id,
                            title=matched_node.title,
                            domain=matched_node.domain,
                            target=matched_node.target,
                        )
                        dirty = _dirty_files_for_work_unit(diff_text, probe_wu)
                        if dirty:
                            return (
                                f"Refusing to resolve DAG node '{matched_node.node_key}' as no-op: "
                                f"uncommitted changes exist in the worktree ({', '.join(dirty[:5])}). "
                                "Run validation and commit instead."
                            )
                    resolved_wu = WorkUnit(
                        id=new_id("wu"),
                        task_id=task.id,
                        title=matched_node.title,
                        domain=matched_node.domain,
                        target=matched_node.target,
                        pipeline_template=matched_node.pipeline_template
                        or self._config.resolve_template_for_domain(matched_node.domain).name,
                        complexity=matched_node.complexity or "simple",
                        skills=list(matched_node.skills),
                        prompt=matched_node.prompt or task.prompt,
                        current_stage_name="resolve",
                        status="COMPLETED",
                        summary=clean_summary[:1000],
                        dag_node_id=matched_node.id,
                    )
                    await self._storage.upsert_work_unit(resolved_wu)
                    await self._sync_dag_node_for_work_unit(resolved_wu, completed=True)
                    if resolved_units is not None:
                        resolved_units.append(resolved_wu)
                    await self._storage.append_event(
                        TaskEvent(
                            id=new_id("evt"),
                            task_id=task.id,
                            source="session_runner",
                            event_type="WORK_UNIT_RESOLVED",
                            content=f"[{resolved_wu.id}] Resolved DAG node '{matched_node.node_key}' as COMPLETED: {clean_summary}",
                            metadata={
                                "work_unit_id": resolved_wu.id,
                                "dag_node_id": matched_node.id,
                                "node_key": matched_node.node_key,
                                "target": matched_node.target or "",
                                "summary": clean_summary[:500],
                            },
                        )
                    )
                    if event_callback is not None:
                        event_callback(
                            "WORK_UNIT_RESOLVED",
                            {
                                "work_unit_id": resolved_wu.id,
                                "dag_node_id": matched_node.id,
                                "target": matched_node.target or "",
                                "content": clean_summary,
                            },
                        )
                    return (
                        f"Resolved DAG node '{matched_node.node_key}' ({resolved_wu.id}) as COMPLETED."
                    )
            if err_msg is not None or target_wu is None:
                return err_msg or "No matching WorkUnit found to resolve."

            all_wus_now = await self._storage.list_work_units(task.id)
            is_superseded = target_wu.id in _superseded_work_unit_ids(all_wus_now)

            # Guard 2: Never bypass an active failed build/validation gate as a no-op,
            # unless a replacement WorkUnit has already superseded and completed it.
            if (
                not is_superseded
                and target_wu.current_stage_name in _BLOCKED_NOOP_STAGES
                and (target_wu.gate_attempts or target_wu.status == "ESCALATED")
            ):
                return (
                    f"Refusing to resolve '{target_wu.id}' as no-op: escalated from "
                    f"build/validation stage '{target_wu.current_stage_name}'. "
                    "Fix the failure or re-dispatch instead."
                )

            # Guard 3: Never resolve as no-op when uncommitted edits exist for the target.
            if target_wu.domain in self._config.workspace.sub_repos:
                try:
                    diff_text = await self._worktree.get_git_diff(
                        task.id, sub_repos=[target_wu.domain]
                    )
                except Exception:
                    diff_text = ""
                dirty = _dirty_files_for_work_unit(diff_text, target_wu)
                if dirty:
                    return (
                        f"Refusing to resolve '{target_wu.id}' as no-op: uncommitted "
                        f"changes exist in the worktree ({', '.join(dirty[:5])}). "
                        "Run validation and commit instead."
                    )

            target_wu.status = "COMPLETED"
            target_wu.summary = clean_summary[:1000]
            await self._storage.upsert_work_unit(target_wu)
            await self._sync_dag_node_for_work_unit(target_wu, completed=True)
            if resolved_units is not None and all(u.id != target_wu.id for u in resolved_units):
                resolved_units.append(target_wu)
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="session_runner",
                    event_type="WORK_UNIT_RESOLVED",
                    content=f"[{target_wu.id}] Resolved as COMPLETED (no changes required): {clean_summary}",
                    metadata={
                        "work_unit_id": target_wu.id,
                        "target": target_wu.target or "",
                        "summary": clean_summary[:500],
                    },
                )
            )
            if event_callback is not None:
                event_callback(
                    "WORK_UNIT_RESOLVED",
                    {
                        "work_unit_id": target_wu.id,
                        "target": target_wu.target or "",
                        "content": clean_summary,
                    },
                )
            return f"Resolved {target_wu.id} ({target_wu.domain}/{target_wu.target or 'general'}) as COMPLETED."

        return _on_resolve

    def _make_commit_verified_callback(
        self,
        task: Task,
        *,
        default_work_unit: WorkUnit | None = None,
        restrict_to_default: bool = False,
        resolved_units: list[WorkUnit] | None = None,
        event_callback: EventCallback | None = None,
    ) -> Any:
        async def _on_commit_verified(
            *,
            summary: str = "",
            work_unit_id: str = "",
            commit_message: str = "",
        ) -> str:
            target_wu, err_msg = await self._resolve_target_work_unit(
                task.id,
                work_unit_id,
                default_work_unit=default_work_unit,
                restrict_to_default=restrict_to_default,
                action_label="commit",
                empty_message="No matching WorkUnit found to validate and commit.",
            )
            if err_msg is not None or target_wu is None:
                return err_msg or "No matching WorkUnit found to validate and commit."

            if target_wu.domain not in self._config.workspace.sub_repos:
                return f"Domain '{target_wu.domain}' is not a git sub-repository."

            diff_text = await self._worktree.get_git_diff(
                task.id, sub_repos=[target_wu.domain]
            )
            dirty = _dirty_files_for_work_unit(diff_text, target_wu)
            if not dirty:
                return (
                    f"No uncommitted changes found in '{target_wu.domain}' for '{target_wu.id}'. "
                    "Use `resolve_work_unit` if no file changes are needed."
                )

            validators = list(
                self._config.pipeline.domain_test_targets.get(target_wu.domain, ())
            )
            if target_wu.domain == "packages" and target_wu.target:
                validators = ["pkg::verify", "pkg::resolve", "pkg::build"]

            for validator in validators:
                ok, out = await self._just_tools.run_validator(
                    validator,
                    task_id=task.id,
                    domain=target_wu.domain,
                    target=target_wu.target,
                )
                if not ok:
                    compact_out = compact_command_output(out, max_chars=2000)
                    return (
                        f"Validation `{validator}` failed for '{target_wu.id}'; refusing to commit:\n"
                        f"{compact_out}"
                    )

            clean_msg = (
                commit_message.strip()
                or f"wintermute({target_wu.domain}): {target_wu.title}"
            )
            sha = await self._worktree.commit_changes(
                task.id,
                clean_msg,
                sub_repos=[target_wu.domain],
                target=target_wu.target,
            )
            if not sha:
                return f"Nothing was committed for '{target_wu.id}'."

            now_ts = time.time()
            target_wu.last_gate_passed_at = now_ts
            target_wu.commit_sha = sha
            target_wu.current_stage_name = "commit"
            target_wu.status = "COMPLETED"
            clean_summary = (
                summary.strip()
                or target_wu.summary
                or f"Validated ({', '.join(validators) or 'clean'}) and committed {sha[:7]}."
            )
            target_wu.summary = clean_summary[:1000]
            await self._storage.upsert_work_unit(target_wu)
            await self._sync_dag_node_for_work_unit(target_wu, completed=True)

            # Also mark earlier escalated sibling WorkUnits targeting the exact same dirty repo/target
            # as COMPLETED when the repo is now clean so stale blockers do not linger.
            remaining_diff = await self._worktree.get_git_diff(
                task.id, sub_repos=[target_wu.domain]
            )
            for sib in await self._storage.list_work_units(task.id):
                if sib.id == target_wu.id or sib.status != "ESCALATED" or sib.domain != target_wu.domain:
                    continue
                if not _dirty_files_for_work_unit(remaining_diff, sib):
                    sib.commit_sha = sha
                    sib.current_stage_name = "commit"
                    sib.status = "COMPLETED"
                    sib.summary = f"Committed via {target_wu.id} ({sha[:7]})."
                    await self._storage.upsert_work_unit(sib)
                    await self._sync_dag_node_for_work_unit(sib, completed=True)

            if resolved_units is not None and all(u.id != target_wu.id for u in resolved_units):
                resolved_units.append(target_wu)
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="session_runner",
                    event_type="WORK_UNIT_COMMITTED",
                    content=f"[{target_wu.id}] Validated and committed ({sha})",
                    metadata={"work_unit_id": target_wu.id, "commit_sha": sha},
                )
            )
            if event_callback is not None:
                event_callback(
                    "WORK_UNIT_COMMITTED",
                    {"work_unit_id": target_wu.id, "commit_sha": sha, "content": clean_summary},
                )
            return (
                f"Validated ({', '.join(validators) or 'ok'}) and committed {target_wu.id} "
                f"({target_wu.domain}/{target_wu.target or 'general'}) at `{sha[:7]}`."
            )

        return _on_commit_verified

    async def _execute_ask_path(
        self,
        task: Task,
        route: RequestRoute,
        event_callback: EventCallback | None,
        *,
        turn_prompt: str | None = None,
        is_follow_up: bool = False,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> tuple[list[WorkUnit], list[str], bool, str]:
        """Answer project/codebase questions read-only using the Researcher agent (hydrogen/low)."""
        if event_callback:
            event_callback(
                "route",
                {
                    "mode": "ask",
                    "domains": route.sub_domains,
                    "pipeline_template": "researcher_qa",
                },
            )
        msg = (turn_prompt or task.prompt).strip()
        if not msg and attachments:
            msg = "Please inspect the attached screenshot(s) and respond accordingly."
        repos = ", ".join(self._config.workspace.sub_repos) or "bootstrap, docs, fstools, installer, packages, straylight, wintermute"
        if is_follow_up:
            prompt = (
                f"User follow-up question about the Freeside project/codebase:\n{msg}\n\n"
                "Answer concisely and accurately using read-only codebase/docs inspection, citing "
                "exact relative file paths and symbol names. Do not modify files."
            )
        else:
            prompt = (
                f"User question about the Freeside project/codebase (workspace sub-repos: {repos}):\n{msg}\n\n"
                "Inspect the relevant source files and documentation (`docs/`, sub-repo code, manifests, "
                "or memory) read-only using `search_directory`, `find_file`, `view_file`, `list_directory`, "
                "`search_memory`, or `@read_only` tools. Provide a clear, grounded answer citing exact "
                "relative file paths and symbol names. Do not modify any files."
            )
        answer_text = await self._invoke_orchestrator_turn(
            task,
            role=AgentRole.RESEARCHER,
            stage_name="researcher_qa",
            domain=route.domain,
            prompt=prompt,
            model_override=model_override,
            conversation_id=task.conversation_id,
            persist_conversation_id=True,
            is_follow_up=is_follow_up,
            use_worktree=False if use_worktree is None else use_worktree,
            interaction_callback=interaction_callback,
            event_callback=event_callback,
            attachments=attachments,
        )
        summary = answer_text.strip() or "No answer generated."
        await self._finalize_task_status(task, [], summary)
        return [], ["researcher_qa"], task.status == TaskStatus.COMPLETED, summary

    async def _execute_dag_nodes(
        self,
        task: Task,
        dag_nodes: Sequence[DagNode],
        *,
        stage_history: list[str],
        fast_path_ids: set[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        allow_recovery: bool = True,
    ) -> tuple[list[PipelineRunResult], str]:
        """Execute DAG nodes in topological order, parallelizing independent ready nodes."""
        if not dag_nodes:
            return [], ""

        try:
            ordered_nodes = validate_dag(dag_nodes)
        except DagValidationError:
            ordered_nodes = list(dag_nodes)

        existing_wus = await self._storage.list_work_units(task.id)
        completed_node_ids = {
            w.dag_node_id
            for w in existing_wus
            if w.dag_node_id and w.status == "COMPLETED"
        }
        completed_keys: set[str] = {
            n.node_key for n in ordered_nodes if n.id in completed_node_ids
        }
        active_keys: set[str] = set()
        failed_keys: set[str] = set()

        parallel = task.mode == "multi"
        if parallel:
            wt_kwargs: dict[str, Any] = {}
            if use_worktree is False:
                wt_kwargs["use_worktree"] = False
            await self._worktree.ensure_worktree(task.id, **wt_kwargs)

        max_sub = max(1, self._config.concurrency.max_concurrent_subagents_per_task)
        sem = asyncio.Semaphore(max_sub) if parallel else None

        outcomes: list[PipelineRunResult] = []
        summaries: list[str] = []

        async def _run_node(node: DagNode) -> tuple[DagNode, list[WorkUnit], list[str], bool, str]:
            all_wus_now = await self._storage.list_work_units(task.id)
            wu = next(
                (
                    w
                    for w in reversed(all_wus_now)
                    if w.dag_node_id == node.id and w.status == "PENDING"
                ),
                None,
            )
            if wu is None:
                attempt_num = (
                    max((w.attempt for w in all_wus_now if w.dag_node_id == node.id), default=0) + 1
                )
                wu = WorkUnit(
                    id=new_id("wu"),
                    task_id=task.id,
                    title=node.title,
                    domain=node.domain,
                    target=node.target,
                    pipeline_template=node.pipeline_template
                    or self._config.resolve_template_for_domain(node.domain).name,
                    complexity=node.complexity or "simple",
                    skills=list(node.skills),
                    prompt=node.prompt or task.prompt,
                    dag_node_id=node.id,
                    attempt=attempt_num,
                    kind="execution",
                )
                await self._storage.upsert_work_unit(wu)
                await self._emit_work_unit_event(
                    task.id,
                    wu,
                    "WORK_UNIT_DISPATCHED",
                    f"[{wu.id}] Dispatched DAG node '{node.node_key}' ({node.domain}/{node.target or 'general'})",
                    event_callback=event_callback,
                )
            elif fast_path_ids and wu.id in fast_path_ids and event_callback is not None:
                event_callback(
                    "route",
                    {
                        "mode": "fast_path",
                        "domain": wu.domain,
                        "pipeline_template": wu.pipeline_template,
                        "skills": wu.skills,
                    },
                )

            node.status = "RUNNING"
            node.active_work_unit_id = wu.id
            node.updated_at = utcnow_iso()
            await self._storage.upsert_dag_node(node)

            if sem is not None:
                async with sem:
                    wus, hist, ok, node_summary = await self._run_work_unit_with_recovery(
                        task,
                        wu,
                        model_override=model_override,
                        use_worktree=use_worktree,
                        event_callback=event_callback,
                        interaction_callback=interaction_callback,
                        finalize=False,
                        allow_escalation=allow_recovery,
                    )
            else:
                wus, hist, ok, node_summary = await self._run_work_unit_with_recovery(
                    task,
                    wu,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    event_callback=event_callback,
                    interaction_callback=interaction_callback,
                    finalize=False,
                    allow_escalation=allow_recovery,
                )
            return node, wus, hist, ok, node_summary

        running_tasks: dict[asyncio.Task[Any], DagNode] = {}
        try:
            while True:
                if task.status in {
                    TaskStatus.PAUSED_BUDGET,
                    TaskStatus.PAUSED,
                    TaskStatus.CANCELLED,
                }:
                    break

                ready_nodes = compute_ready_nodes(
                    ordered_nodes,
                    completed_keys=completed_keys,
                    active_keys=active_keys,
                    failed_keys=failed_keys,
                )
                def _record_node_result(
                    res_tuple: tuple[DagNode, list[WorkUnit], list[str], bool, str],
                ) -> None:
                    n_obj, wus, hist, ok, node_summary = res_tuple
                    active_keys.discard(n_obj.node_key)
                    stage_history.extend(f"{n_obj.domain}:{s}" for s in hist)
                    final_wu = wus[-1]
                    outcomes.append(
                        PipelineRunResult(
                            completed=ok,
                            work_unit=final_wu,
                            escalated_to_tech_lead=(final_wu.status == WorkUnitStatus.ESCALATED),
                            escalation_reason=final_wu.summary if not ok else "",
                            stage_history=hist,
                        )
                    )
                    if node_summary:
                        label = f"{n_obj.domain}/{n_obj.target}" if n_obj.target else n_obj.domain
                        summaries.append(f"[{label}] {node_summary}")
                    if ok:
                        completed_keys.add(n_obj.node_key)
                    else:
                        failed_keys.add(n_obj.node_key)

                if parallel:
                    for node in ready_nodes:
                        active_keys.add(node.node_key)
                        t = asyncio.create_task(_run_node(node))
                        running_tasks[t] = node
                    if not running_tasks:
                        break
                    done, _ = await asyncio.wait(
                        running_tasks.keys(), return_when=asyncio.FIRST_COMPLETED
                    )
                    done_list = list(done)
                else:
                    if not ready_nodes:
                        break
                    node = ready_nodes[0]
                    active_keys.add(node.node_key)
                    _record_node_result(await _run_node(node))
                    continue

                for finished in done_list:
                    running_tasks.pop(finished, None)
                    _record_node_result(await finished)
        finally:
            for pending_task in running_tasks:
                if not pending_task.done():
                    pending_task.cancel()

        # Mark any downstream nodes blocked by failed upstream nodes
        if failed_keys:
            blocked_keys = compute_blocked_downstream(ordered_nodes, failed_keys=failed_keys)
            for node in ordered_nodes:
                if node.node_key in blocked_keys and node.status not in {"COMPLETED", "FAILED", "ESCALATED"}:
                    node.status = "BLOCKED"
                    node.updated_at = utcnow_iso()
                    await self._storage.upsert_dag_node(node)

        return outcomes, "\n".join(s for s in summaries if s)

    async def _execute_swarm_path(
        self,
        task: Task,
        route: RequestRoute,
        event_callback: EventCallback | None,
        *,
        turn_prompt: str | None = None,
        is_follow_up: bool = False,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> tuple[list[WorkUnit], list[str], bool, str]:
        route_mode = "orchestrator"
        if event_callback:
            event_callback(
                "route",
                {
                    "mode": route_mode,
                    "domains": route.sub_domains,
                    "pipeline_template": route.pipeline_template,
                },
            )

        existing = await self._storage.list_work_units(task.id)
        queued_units: list[WorkUnit] = [
            wu for wu in existing if wu.status not in {"COMPLETED", "FAILED", "ESCALATED"}
        ]
        fast_path_ids: set[str] = set()
        lead_text = ""
        stage_history: list[str] = []
        resolved_this_turn: list[WorkUnit] = []
        coordinator_report: dict[str, Any] = {}
        on_status = self._make_status_callback(task.id)
        on_resolve = self._make_resolve_callback(
            task,
            resolved_units=resolved_this_turn,
            event_callback=event_callback,
        )
        on_commit_verified = self._make_commit_verified_callback(
            task,
            resolved_units=resolved_this_turn,
            event_callback=event_callback,
        )
        on_create_pr = self._make_create_pr_callback(
            task,
            report_holder=coordinator_report,
            event_callback=event_callback,
        )
        on_complete_session = self._make_complete_session_callback(
            task,
            report_holder=coordinator_report,
            event_callback=event_callback,
            create_pr_callback=on_create_pr,
        )

        # On a fresh turn (no pending paused WorkUnits waiting to resume), let the unified
        # Orchestrator converse, research, plan, and dispatch single/batched WorkUnits or a DAG.
        in_turn = bool(self._config.pipeline.in_turn_orchestration)
        scope_locks: dict[tuple[str, str], asyncio.Lock] = {}
        executed_in_turn_ids: set[str] = set()
        in_turn_outcomes: list[PipelineRunResult] = []
        in_turn_dag_node_ids: set[str] = set()
        submitted_dag_nodes: list[DagNode] = []
        if not queued_units or is_follow_up:
            dispatched_this_turn: list[WorkUnit] = []
            turn_prompt_str = turn_prompt or ""
            is_plan_qa_turn = turn_prompt_str.lstrip().startswith(PLAN_QA_PREFIX)

            turn_answer_text = turn_prompt_str.strip()
            if turn_answer_text.lower().startswith("user answered your question") and "):" in turn_answer_text:
                turn_answer_text = turn_answer_text.split("):", 1)[1].strip()
            is_explicit_approval_followup = bool(
                is_follow_up
                and not is_plan_qa_turn
                and _is_explicit_plan_approval(turn_answer_text)
            )
            if (
                bool(task.plan_mode)
                and not task.plan_approved
                and is_explicit_approval_followup
            ):
                task.plan_approved = True
                task.updated_at = utcnow_iso()
                await self._storage.upsert_task(task)
            require_plan_approval = (
                bool(task.plan_mode)
                and not task.plan_approved
                and not existing
                and (is_plan_qa_turn or not is_follow_up or not is_explicit_approval_followup)
            ) or is_plan_qa_turn
            plan_state: dict[str, bool] | None = (
                {"approved": False, "saw_qa": is_plan_qa_turn}
                if require_plan_approval
                else None
            )
            turn_interaction = interaction_callback
            if plan_state is not None and interaction_callback is not None:
                async def _plan_aware_interaction(questions: list[dict[str, Any]]) -> list[str]:
                    is_plan_prompt = _is_plan_approval_questions(questions)
                    if (
                        bool(task.plan_mode)
                        and is_plan_prompt
                        and not is_plan_qa_turn
                        and not (plan_state.get("saw_qa") and (task.plan_markdown or "").strip())
                    ):
                        q_parts = [
                            str(q.get("question", "")).strip()
                            for q in questions
                            if isinstance(q, dict) and str(q.get("question", "")).strip()
                        ]
                        combined_q = "\n\n".join(q_parts).strip()
                        lower_q = combined_q.lower()
                        is_short_prompt = (
                            not combined_q
                            or lower_q.startswith("review the proposed plan above")
                            or (
                                "\n" not in combined_q
                                and len(combined_q) < 120
                                and not combined_q.lstrip().startswith("#")
                            )
                        )
                        captured = ""
                        if not is_short_prompt:
                            captured = combined_q.split("### WorkUnit Status Ledger", 1)[0].strip()
                        else:
                            msgs = await self._storage.list_task_messages(task.id)
                            latest_non_user = next(
                                (
                                    m.content
                                    for m in reversed(msgs)
                                    if m.sender != "user" and m.content.strip()
                                ),
                                "",
                            )
                            if latest_non_user:
                                captured = latest_non_user.split(
                                    "### WorkUnit Status Ledger", 1
                                )[0].strip()
                            elif combined_q and not lower_q.startswith("review the proposed plan above"):
                                captured = combined_q
                        if captured:
                            task.plan_markdown = captured
                        task.plan_approved = False
                        task.updated_at = utcnow_iso()
                        await self._storage.upsert_task(task)

                    answers = await interaction_callback(questions)
                    is_qa_answer = any(
                        str(a).lstrip().startswith(PLAN_QA_PREFIX)
                        for a in (answers or [])
                    )
                    if is_qa_answer:
                        plan_state["saw_qa"] = True
                    elif (
                        answers
                        and not any("revise" in str(a).lower() for a in answers)
                        and (
                            any(_is_explicit_plan_approval(str(a)) for a in answers)
                            or (
                                _is_plan_approval_questions(questions)
                                and any("approve" in str(a).lower() for a in answers)
                            )
                        )
                    ):
                        plan_state["approved"] = True
                        plan_state["saw_qa"] = False
                        task.plan_approved = True
                        task.updated_at = utcnow_iso()
                        await self._storage.upsert_task(task)
                    else:
                        plan_state["saw_qa"] = False
                        task.plan_approved = False
                        task.updated_at = utcnow_iso()
                        await self._storage.upsert_task(task)
                    return answers

                turn_interaction = _plan_aware_interaction

            on_dispatch = self._make_dispatch_collector(
                task,
                dispatched_this_turn,
                default_complexity=route.complexity,
                default_skills=route.skills,
                fast_path_ids=fast_path_ids,
                plan_state=plan_state,
                event_callback=event_callback,
                in_turn=in_turn,
                scope_locks=scope_locks,
                executed_in_turn_ids=executed_in_turn_ids,
                in_turn_outcomes=in_turn_outcomes,
                stage_history=stage_history,
                model_override=model_override,
                use_worktree=use_worktree,
                interaction_callback=turn_interaction,
            )
            on_batch_dispatch = (
                self._make_batch_dispatch_callback(
                    task,
                    dispatched_this_turn,
                    default_complexity=route.complexity,
                    default_skills=route.skills,
                    fast_path_ids=fast_path_ids,
                    plan_state=plan_state,
                    event_callback=event_callback,
                    scope_locks=scope_locks,
                    executed_in_turn_ids=executed_in_turn_ids,
                    in_turn_outcomes=in_turn_outcomes,
                    stage_history=stage_history,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=turn_interaction,
                )
                if in_turn
                else None
            )
            on_submit_dag = self._make_submit_dag_callback(
                task,
                submitted_dag_nodes,
                default_complexity=route.complexity,
                default_skills=route.skills,
                plan_state=plan_state,
                event_callback=event_callback,
                in_turn=in_turn,
                fast_path_ids=fast_path_ids,
                executed_in_turn_ids=executed_in_turn_ids,
                in_turn_dag_node_ids=in_turn_dag_node_ids,
                in_turn_outcomes=in_turn_outcomes,
                stage_history=stage_history,
                model_override=model_override,
                use_worktree=use_worktree,
                interaction_callback=turn_interaction,
            )
            on_troubleshoot = (
                self._make_troubleshoot_callback(
                    task,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=turn_interaction,
                    event_callback=event_callback,
                )
                if in_turn
                else None
            )
            on_retry = (
                self._make_retry_callback(
                    task,
                    execute_in_turn=True,
                    scope_locks=scope_locks,
                    executed_in_turn_ids=executed_in_turn_ids,
                    in_turn_outcomes=in_turn_outcomes,
                    stage_history=stage_history,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=turn_interaction,
                    event_callback=event_callback,
                )
                if in_turn
                else None
            )
            on_replace = (
                self._make_replace_callback(
                    task,
                    execute_in_turn=True,
                    scope_locks=scope_locks,
                    executed_in_turn_ids=executed_in_turn_ids,
                    in_turn_outcomes=in_turn_outcomes,
                    stage_history=stage_history,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=turn_interaction,
                    event_callback=event_callback,
                )
                if in_turn
                else None
            )
            halted_reasons: list[dict[str, str]] = []

            stage_history.append("orchestrator_turn")
            lead_text = await self._run_orchestrator_turn(
                task,
                route,
                turn_prompt=turn_prompt,
                is_follow_up=is_follow_up,
                existing_work_units=existing,
                dispatch_callback=on_dispatch,
                batch_dispatch_callback=on_batch_dispatch,
                submit_dag_callback=on_submit_dag,
                troubleshoot_callback=on_troubleshoot,
                retry_work_unit_callback=on_retry,
                replace_work_unit_callback=on_replace,
                resolve_callback=on_resolve,
                commit_verified_callback=on_commit_verified,
                status_callback=on_status,
                complete_session_callback=on_complete_session,
                create_pr_callback=on_create_pr,
                model_override=model_override,
                use_worktree=use_worktree,
                interaction_callback=turn_interaction,
                event_callback=event_callback,
                halted_reasons=halted_reasons,
                attachments=attachments,
            )

            if task.status == TaskStatus.PAUSED_BUDGET:
                await self._finalize_task_status(task, in_turn_outcomes, lead_text)
                wus_now = (
                    await self._storage.list_work_units(task.id)
                    if in_turn_outcomes
                    else existing
                )
                return wus_now, stage_history, False, lead_text
            if not dispatched_this_turn and not submitted_dag_nodes and not queued_units:
                refreshed = await self._storage.list_work_units(task.id)
                summary = (
                    lead_text.strip()
                    or str(coordinator_report.get("summary") or "").strip()
                    or "Session turn completed."
                )
                if resolved_this_turn and refreshed:
                    wt_status = await self._get_worktree_dirty_summary(task.id)
                    ledger = format_work_unit_ledger(refreshed, worktree_status=wt_status)
                    summary = f"{summary}\n\n{ledger}"
                    synth_outcomes = _effective_work_unit_outcomes(refreshed)
                    all_ok = all(o.completed for o in synth_outcomes)
                    await self._finalize_task_status(
                        task,
                        synth_outcomes,
                        summary,
                        coordinator_report=coordinator_report or None,
                        halted_reasons=halted_reasons,
                    )
                    return refreshed, stage_history, all_ok, summary
                # Conversational / planning turn without WorkUnit execution (or halted before dispatch).
                if (
                    plan_state is not None
                    and not plan_state.get("approved", False)
                    and not halted_reasons
                    and task.status not in {TaskStatus.PAUSED_BUDGET, TaskStatus.PAUSED, TaskStatus.CANCELLED}
                ):
                    is_qa_context = is_plan_qa_turn or bool(plan_state.get("saw_qa"))
                    if is_qa_context and (task.plan_markdown or "").strip():
                        # Preserve the active plan untouched when answering a Q&A turn in chat.
                        task.plan_approved = False
                    elif not is_qa_context:
                        captured_plan = summary.split("### WorkUnit Status Ledger", 1)[0].strip()
                        if captured_plan and captured_plan != "Session turn completed.":
                            task.plan_markdown = captured_plan
                        task.plan_approved = False
                        task.review_summary = summary[:1000]
                    else:
                        task.plan_approved = False
                    plan_q_text = (
                        "Review the proposed plan above. Approve to start implementation, "
                        "or reply with requested changes."
                    )
                    plan_questions = [
                        {
                            "question": plan_q_text,
                            "options": [
                                {"id": "approve", "text": "Approve plan and start implementation"},
                                {"id": "revise", "text": "Revise plan"},
                            ],
                            "is_multi_select": False,
                        }
                    ]
                    task.status = TaskStatus.WAITING_FOR_INPUT
                    task.pending_question = plan_q_text
                    if not (is_qa_context and (task.plan_markdown or "").strip()):
                        task.review_summary = summary[:1000]
                    task.error_message = None
                    task.updated_at = utcnow_iso()
                    await self._storage.upsert_task(task)
                    await self._storage.append_event(
                        TaskEvent(
                            id=new_id("evt"),
                            task_id=task.id,
                            source="session_runner",
                            event_type="TASK_WAITING_FOR_INPUT",
                            content=plan_q_text,
                            metadata={"questions": plan_questions, "plan_approval": True},
                        )
                    )
                    if event_callback is not None:
                        event_callback(
                            "TASK_WAITING_FOR_INPUT",
                            {"content": plan_q_text, "questions": plan_questions},
                        )
                    return refreshed, stage_history, True, summary
                await self._finalize_task_status(
                    task,
                    [],
                    summary,
                    coordinator_report=coordinator_report or None,
                    halted_reasons=halted_reasons,
                )
                turn_ok = task.status not in {TaskStatus.BLOCKED, TaskStatus.FAILED}
                return refreshed, stage_history, turn_ok, summary
            queued_units.extend(
                w for w in dispatched_this_turn if w.id not in executed_in_turn_ids
            )
        else:
            stage_history.append("orchestrator_turn")

        all_wus_after_turn = await self._storage.list_work_units(task.id)
        terminal_wu_ids = {
            w.id
            for w in all_wus_after_turn
            if w.status in {"COMPLETED", "FAILED", "ESCALATED"}
        }
        queued_units = [w for w in queued_units if w.id not in terminal_wu_ids]
        completed_node_ids = {
            w.dag_node_id
            for w in all_wus_after_turn
            if w.dag_node_id and w.status == "COMPLETED"
        }
        all_dag_nodes = await self._storage.list_dag_nodes(task.id)
        pending_dag_nodes = [
            n
            for n in all_dag_nodes
            if n.id not in in_turn_dag_node_ids
            and n.id not in completed_node_ids
            and n.status in {"PENDING", "RUNNING"}
        ]
        if (
            in_turn
            and not queued_units
            and not pending_dag_nodes
            and (in_turn_outcomes or resolved_this_turn)
        ):
            outcomes = list(in_turn_outcomes) or _effective_work_unit_outcomes(all_wus_after_turn)
            base_summary_batch = lead_text.strip()
        elif all_dag_nodes and (
            (not in_turn and submitted_dag_nodes)
            or bool(pending_dag_nodes)
        ):
            runnable_nodes = [
                n for n in all_dag_nodes if n.status not in {"FAILED", "ESCALATED", "BLOCKED"}
            ]
            outcomes, base_summary_batch = await self._execute_dag_nodes(
                task,
                runnable_nodes,
                stage_history=stage_history,
                fast_path_ids=fast_path_ids,
                model_override=model_override,
                use_worktree=use_worktree,
                event_callback=event_callback,
                interaction_callback=interaction_callback,
            )
        else:
            outcomes, base_summary_batch = await self._execute_work_unit_batch(
                task,
                queued_units,
                stage_history=stage_history,
                fast_path_ids=fast_path_ids,
                model_override=model_override,
                use_worktree=use_worktree,
                event_callback=event_callback,
                interaction_callback=interaction_callback,
                allow_recovery=True,
            )

        all_work_units = await self._storage.list_work_units(task.id)
        all_dag_nodes = await self._storage.list_dag_nodes(task.id)
        if all_dag_nodes:
            all_completed = len(_incomplete_dag_nodes(all_dag_nodes, all_work_units)) == 0
        else:
            all_completed = bool(outcomes) and all(o.completed for o in outcomes)
        base_summary = (
            (coordinator_report.get("summary") or "").strip()
            or base_summary_batch
            or (lead_text or "Session turn finished.")
        )
        ledger_report = ""
        if all_work_units and task.status != TaskStatus.PAUSED_BUDGET:
            wt_status = await self._get_worktree_dirty_summary(task.id)
            ledger_report = format_work_unit_ledger(all_work_units, worktree_status=wt_status)
            combined_summary = f"{base_summary}\n\n{ledger_report}"
        else:
            combined_summary = base_summary

        # Once all WorkUnits complete in a worktree session, give the orchestrator a wrap-up
        # turn (if it has not already submitted a completion report) to verify clean local commits and finalize.
        if (
            all_completed
            and task.status != TaskStatus.PAUSED_BUDGET
            and use_worktree is not False
            and not coordinator_report.get("summary")
        ):
            stage_history.append("orchestrator_wrap_up")
            wrap_prompt = (
                "All WorkUnits in this session have completed.\n"
                "Verify the Worktree Git Status. Whenever any repository was modified, ensure all verified "
                "changes are committed locally on the session branch (never leave uncommitted edits), "
                "and call `complete_session(summary=..., highlights=..., follow_ups=...)` "
                "to record the final completion report for user review. Do NOT push or call "
                "`create_pull_request` before user approval — pushing and PR creation happen when "
                "the user approves the changes in the Review drawer."
            )
            wrap_text = await self._run_orchestrator_turn(
                task,
                route,
                turn_prompt=wrap_prompt,
                is_follow_up=True,
                existing_work_units=all_work_units,
                resolve_callback=on_resolve,
                commit_verified_callback=on_commit_verified,
                status_callback=on_status,
                complete_session_callback=on_complete_session,
                create_pr_callback=on_create_pr,
                model_override=model_override,
                use_worktree=use_worktree,
                interaction_callback=interaction_callback,
                event_callback=event_callback,
            )
            if coordinator_report.get("summary"):
                clean_coord_summary = str(coordinator_report["summary"]).strip()
                combined_summary = (
                    f"{clean_coord_summary}\n\n{ledger_report}"
                    if ledger_report
                    else clean_coord_summary
                )
            elif wrap_text and wrap_text.strip():
                combined_summary = (
                    f"{wrap_text.strip()}\n\n{ledger_report}"
                    if ledger_report
                    else wrap_text.strip()
                )

        await self._finalize_task_status(
            task,
            outcomes,
            combined_summary,
            coordinator_report=coordinator_report or None,
        )
        return all_work_units, stage_history, all_completed, combined_summary

    async def _invoke_orchestrator_turn(
        self,
        task: Task,
        *,
        role: AgentRole,
        stage_name: str,
        domain: str,
        prompt: str,
        work_unit: WorkUnit | None = None,
        dispatch_callback: Any = None,
        batch_dispatch_callback: Any = None,
        submit_dag_callback: Any = None,
        troubleshoot_callback: Any = None,
        retry_work_unit_callback: Any = None,
        replace_work_unit_callback: Any = None,
        escalate_callback: Any = None,
        resolve_callback: Any = None,
        commit_verified_callback: Any = None,
        status_callback: Any = None,
        complete_session_callback: Any = None,
        create_pr_callback: Any = None,
        focus_callback: Any = None,
        steps_callback: Any = None,
        model_override: str | None = None,
        thinking_level_override: str | None = None,
        conversation_id: str | None = None,
        persist_conversation_id: bool = False,
        is_follow_up: bool = False,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
        halted_reasons: list[dict[str, str]] | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> str:
        """Shared orchestrator execution helper for Coordinator and Tech Lead turns."""
        role_cfg = self._config.agents[role.value]
        model_profile = self._config.models[model_override or role_cfg.model]
        wt_kwargs: dict[str, Any] = {}
        if use_worktree is False:
            wt_kwargs["use_worktree"] = False
        wt_info = await self._worktree.ensure_worktree(task.id, **wt_kwargs)
        if not task.worktree_path:
            task.worktree_path = wt_info.root_path
            task.branch_name = wt_info.branch_name
            await self._storage.upsert_task(task)
        if event_callback is not None:
            event_callback(
                "STAGE_STARTED",
                {"stage": stage_name, "kind": "agent", "role": role.value},
            )
        tools = list(
            self._just_tools.get_tools_for(
                role,
                domain=domain,
                task_id=task.id,
                dispatch_callback=dispatch_callback,
                batch_dispatch_callback=batch_dispatch_callback,
                submit_dag_callback=submit_dag_callback,
                troubleshoot_callback=troubleshoot_callback,
                retry_work_unit_callback=retry_work_unit_callback,
                replace_work_unit_callback=replace_work_unit_callback,
                escalate_callback=escalate_callback,
                resolve_callback=resolve_callback,
                commit_verified_callback=commit_verified_callback,
                status_callback=status_callback,
                complete_session_callback=complete_session_callback,
                create_pr_callback=create_pr_callback,
                focus_callback=focus_callback or self._make_focus_callback(task.id, event_callback),
                steps_callback=steps_callback or self._make_steps_callback(task.id, event_callback),
                event_callback=event_callback,
            )
        )
        knowledge_svc = getattr(self._pipeline_engine, "knowledge", None)
        if knowledge_svc is not None:
            mem_tools = knowledge_svc.build_memory_tools(
                default_domain=domain,
                default_target=task.target or task.title,
                read_only=True,
                agent=role.value,
            )
            tools.extend(
                mt
                for mt in mem_tools
                if role_cfg.is_tool_allowed(getattr(mt, "__name__", str(mt)))
            )
            tools.sort(key=lambda fn: getattr(fn, "__name__", str(fn)))
        subagent_tools: dict[str, Sequence[Any]] | None = None
        if role_cfg.allowed_subagents:
            subagent_tools = {}
            for sub_name in role_cfg.allowed_subagents:
                if sub_name not in self._config.agents:
                    continue
                try:
                    sub_role_enum = AgentRole(sub_name)
                except ValueError:
                    continue
                sub_list = list(
                    self._just_tools.get_tools_for(
                        sub_role_enum,
                        domain=domain,
                        task_id=task.id,
                        event_callback=event_callback,
                    )
                )
                if knowledge_svc is not None:
                    sub_cfg = self._config.agents[sub_name]
                    mem_tools = knowledge_svc.build_memory_tools(
                        default_domain=domain,
                        default_target=task.target or task.title,
                        read_only=sub_cfg.read_only,
                        agent=sub_name,
                    )
                    sub_list.extend(
                        mt
                        for mt in mem_tools
                        if sub_cfg.is_tool_allowed(getattr(mt, "__name__", str(mt)))
                    )
                subagent_tools[sub_name] = sub_list
        is_resuming = bool(
            conversation_id and (is_follow_up or self.has_sdk_session(conversation_id))
        )
        effective_budget_scope = (
            BudgetScope.FORWARD_LOOKING if is_resuming else BudgetScope.LIFETIME
        )
        wt_env = {
            "STRAYLIGHT_PACKAGES_ROOT": str(Path(wt_info.root_path) / "packages"),
            "STRAYLIGHT_BUILDER_ROOT": wt_info.build_root,
            "STRAYLIGHT_BUILDER_OUTPUT_ROOT": str(
                Path(wt_info.build_root) / "packages"
            ),
        }
        run_id = new_id("run")
        run_started_at = utcnow_iso()
        tracer = get_tracer()
        with telemetry_context(session_id=task.id, agent=role.value), tracer.start_as_current_span("wintermute.stage") as stage_span:
            stage_span.set_attribute("wintermute.task_id", task.id)
            if work_unit is not None:
                stage_span.set_attribute("wintermute.work_unit_id", work_unit.id)
            stage_span.set_attribute("wintermute.stage", stage_name)
            stage_span.set_attribute("wintermute.stage.kind", "orchestrator")
            stage_span.set_attribute("wintermute.role", role.value)
            stage_span.set_attribute("wintermute.domain", domain)
            stage_t0 = time.perf_counter()
            turn = await self._harness.run_stage_turn(
                task=task,
                work_unit=work_unit,
                role=role,
                prompt=prompt,
                tools=tools,
                worktree_path=wt_info.root_path,
                read_only=role_cfg.read_only,
                budget_scope=effective_budget_scope,
                model_override=model_override,
                thinking_level_override=thinking_level_override,
                conversation_id=conversation_id,
                interaction_callback=interaction_callback,
                event_callback=event_callback,
                subagent_tools=subagent_tools,
                env_overrides=wt_env,
                attachments=attachments,
            )
            wintermute_metrics.record_stage(
                stage=stage_name,
                kind="orchestrator",
                domain=domain,
                outcome="ok",
                duration_ms=(time.perf_counter() - stage_t0) * 1000.0,
            )
        if (
            persist_conversation_id
            and turn.conversation_id
            and turn.conversation_id != task.conversation_id
        ):
            task.conversation_id = turn.conversation_id
            await self._storage.upsert_task(task)
        entry, _ = await self._cost_controller.record_turn_usage(
            task=task,
            role=role,
            model_profile=model_profile,
            usage=turn.usage,
            subagent_run_id=run_id,
        )
        if event_callback is not None:
            event_callback(
                "COST_TICK",
                {
                    "work_unit_id": work_unit.id if work_unit else None,
                    "role": role.value,
                    "model_id": model_profile.model,
                    "usd_cost": entry.usd_cost,
                    "total_tokens": turn.usage.total_tokens,
                },
            )
        await self._storage.upsert_subagent_run(
            SubagentRun(
                id=run_id,
                task_id=task.id,
                work_unit_id=work_unit.id if work_unit else None,
                role=role,
                model_alias=turn.model_alias or model_profile.alias,
                model_id=turn.model_id or model_profile.model,
                status="COMPLETED",
                prompt=prompt[:500],
                summary=turn.response_text[:500],
                prompt_tokens=turn.usage.prompt_tokens,
                cached_tokens=turn.usage.cached_tokens,
                candidate_tokens=turn.usage.candidate_tokens,
                thoughts_tokens=turn.usage.thoughts_tokens,
                total_tokens=turn.usage.total_tokens,
                usd_cost=entry.usd_cost,
                started_at=run_started_at,
                completed_at=utcnow_iso(),
            )
        )
        normalized_stop = (turn.stop_reason or "UNSPECIFIED").removeprefix("StopReason.")
        if normalized_stop in HALT_STOP_REASONS:
            halt_info = {"stage": stage_name, "role": role.value, "stop_reason": normalized_stop}
            if halted_reasons is not None:
                halted_reasons.append(halt_info)
            if event_callback is not None:
                event_callback("STAGE_HALTED", halt_info)
            notice = f"[Note: {role.value} turn halted early due to {normalized_stop}.]"
            return f"{turn.response_text}\n\n{notice}".strip()
        return turn.response_text

    async def _run_orchestrator_turn(
        self,
        task: Task,
        route: RequestRoute,
        *,
        turn_prompt: str | None = None,
        is_follow_up: bool = False,
        existing_work_units: Sequence[WorkUnit] = (),
        dispatch_callback: Any = None,
        batch_dispatch_callback: Any = None,
        submit_dag_callback: Any = None,
        troubleshoot_callback: Any = None,
        retry_work_unit_callback: Any = None,
        replace_work_unit_callback: Any = None,
        resolve_callback: Any = None,
        commit_verified_callback: Any = None,
        status_callback: Any = None,
        complete_session_callback: Any = None,
        create_pr_callback: Any = None,
        focus_callback: Any = None,
        steps_callback: Any = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
        halted_reasons: list[dict[str, str]] | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> str:
        verdict = await self._cost_controller.check_budget(task)
        if not verdict.allowed:
            if self._config.cost.policy.pause_on_budget_exceeded:
                task.status = TaskStatus.PAUSED_BUDGET
                await self._storage.upsert_task(task)
            return verdict.reason

        msg = (turn_prompt or task.prompt).strip()
        if not msg and attachments:
            msg = "Please inspect the attached screenshot(s) and respond accordingly."
        wt_status = (
            await self._get_worktree_dirty_summary(task.id)
            if existing_work_units
            else ""
        )
        ledger_context = (
            f"\n\nCurrent Session WorkUnits:\n{format_work_unit_ledger(existing_work_units, worktree_status=wt_status)}"
            if existing_work_units
            else ""
        )
        if is_follow_up:
            plan_followup_block = ""
            if task.plan_mode and not existing_work_units:
                if msg.lstrip().startswith(PLAN_QA_PREFIX):
                    active_plan_ctx = (
                        f"\n\nCurrent active plan under review:\n{task.plan_markdown}"
                        if task.plan_markdown
                        else ""
                    )
                    plan_followup_block = (
                        "\n\nPLAN MODE Q&A:\n"
                        "- The user is asking a follow-up question about the current plan in chat.\n"
                        "- Answer concisely in chat based on the existing plan and read-only inspection.\n"
                        "- Do NOT modify the plan, do NOT call `ask_question`, do NOT dispatch "
                        "`WorkUnit`s, and do NOT approve the plan."
                        f"{active_plan_ctx}"
                    )
                else:
                    plan_followup_block = (
                        "\n\nPLAN MODE IS ACTIVE:\n"
                        "- If the user approved the plan, dispatch the planned `WorkUnit`s immediately.\n"
                        "- If the user requested changes or a revision, update the plan and call "
                        "`ask_question` with the **complete, self-contained revised markdown plan** inside "
                        "the `question` text (prose outside `ask_question` is not visible while waiting) "
                        "before dispatching any `WorkUnit`s."
                    )
            prompt = (
                f"User follow-up in this session:\n{msg}{ledger_context}{plan_followup_block}\n\n"
                f"Respond directly if this is Q&A/clarification or status reporting, call "
                f"`resolve_work_unit(summary=..., work_unit_id=...)` if confirming an escalated WorkUnit requires no changes, "
                f"call `commit_verified_work_unit(summary=..., work_unit_id=..., commit_message=...)` if valid uncommitted edits "
                f"already exist in the worktree and need validation + commit, "
                f"call `complete_session(summary=..., highlights=..., follow_ups=...)` when wrapping up the session (do NOT push or call `create_pull_request` before user approval in the Review drawer), "
                f"or call `dispatch_work_units(units_json=...)` / `dispatch_work_unit(..., fast_path=True|False)` when ready to execute work."
            )
        else:
            plan_block = ""
            if task.plan_mode and not existing_work_units:
                plan_block = (
                    "\n\nPLAN MODE IS ACTIVE:\n"
                    "1. First inspect the relevant codebase/packages read-only (`@read_only` tools, "
                    "`rig_utils_pkg_check_updates`, `search_memory`, or `researcher` via `invoke_subagent`).\n"
                    "2. Elaborate a concrete, actionable implementation plan (scope, target repos/packages, "
                    "proposed `WorkUnit`s, pipeline templates, and risks).\n"
                    "3. Call `ask_question` to present the plan and ask for explicit approval "
                    "(include options like `\"Approve plan and start implementation\"` and `\"Revise plan\"`). "
                    "IMPORTANT: Put the **complete, self-contained markdown implementation plan** directly inside "
                    "the `question` argument of `ask_question` followed by your approval question — any prose "
                    "written outside `ask_question` is NOT visible to the user while `ask_question` is waiting.\n"
                    "4. Do NOT call `dispatch_work_unit` or `dispatch_work_units` until the user approves the plan. "
                    "Once approved, dispatch the planned `WorkUnit`s immediately."
                )
            prompt = (
                f"Session task ask (detected domains: {', '.join(route.sub_domains)}, "
                f"suggested pipeline: {route.pipeline_template}, complexity: {route.complexity}):\n{msg}{ledger_context}{plan_block}\n\n"
                f"You are the unified Root Orchestrator for this session:\n"
                f"- If this is a question, status check, or discussion, inspect concisely (or invoke `researcher` "
                f"for broad reads) and reply directly without dispatching.\n"
                f"- If it is a clear single-unit ask ready to execute (and not in Plan Mode), call `dispatch_work_unit(..., fast_path=True)`.\n"
                f"- For package-group upgrade requests, ALWAYS run `rig_utils_pkg_check_updates(group=...)` first to discover "
                f"all outdated packages in 1 call (never read manifests or scrape URLs one-by-one), then dispatch all "
                f"outdated packages in 1 call via `dispatch_work_units(units_json=..., default_domain=\"packages\", "
                f"default_pipeline_template=\"package_lifecycle\", default_skills=\"packages-upgrade\")`.\n"
                f"- For multi-repo or multi-component requests, inspect concisely and decompose directly into scoped "
                f"`WorkUnit`s via `dispatch_work_units(units_json=...)` (for `packages`, each `target` must be a bare "
                f"package name like `zlib`, NOT `packages/zlib`)."
            )
        return await self._invoke_orchestrator_turn(
            task,
            role=AgentRole.ORCHESTRATOR,
            stage_name="orchestrator",
            domain=route.domain,
            prompt=prompt,
            dispatch_callback=dispatch_callback,
            batch_dispatch_callback=batch_dispatch_callback,
            submit_dag_callback=submit_dag_callback,
            troubleshoot_callback=troubleshoot_callback,
            retry_work_unit_callback=retry_work_unit_callback,
            replace_work_unit_callback=replace_work_unit_callback,
            resolve_callback=resolve_callback,
            commit_verified_callback=commit_verified_callback,
            status_callback=status_callback,
            complete_session_callback=complete_session_callback,
            create_pr_callback=create_pr_callback,
            model_override=model_override,
            conversation_id=task.conversation_id,
            persist_conversation_id=True,
            is_follow_up=is_follow_up,
            use_worktree=use_worktree,
            interaction_callback=interaction_callback,
            event_callback=event_callback,
            halted_reasons=halted_reasons,
            attachments=attachments,
        )

    async def _next_attempt_for_work_unit(self, task_id: str, work_unit: WorkUnit) -> int:
        if work_unit.dag_node_id:
            all_wus = await self._storage.list_work_units(task_id)
            return (
                max(
                    (w.attempt for w in all_wus if w.dag_node_id == work_unit.dag_node_id),
                    default=work_unit.attempt,
                )
                + 1
            )
        return work_unit.attempt + 1

    async def _execute_recovery_in_turn(
        self,
        task: Task,
        wu: WorkUnit,
        *,
        scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
        executed_in_turn_ids: set[str] | None = None,
        in_turn_outcomes: list[PipelineRunResult] | None = None,
        stage_history: list[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> str:
        lock = (scope_locks if scope_locks is not None else {}).setdefault(
            _scope_lock_key(wu.domain, wu.target), asyncio.Lock()
        )
        async with lock:
            wus, hist, ok, _ = await self._run_work_unit_with_recovery(
                task,
                wu,
                model_override=model_override,
                use_worktree=use_worktree,
                event_callback=event_callback,
                interaction_callback=interaction_callback,
                finalize=False,
                allow_escalation=False,
            )
        final_wu = wus[-1]
        if executed_in_turn_ids is not None:
            executed_in_turn_ids.update(w.id for w in wus)
        if stage_history is not None:
            stage_history.extend(f"{wu.domain}:{s}" for s in hist)
        if in_turn_outcomes is not None:
            new_result = PipelineRunResult(
                completed=ok,
                work_unit=final_wu,
                escalated_to_tech_lead=(final_wu.status == WorkUnitStatus.ESCALATED),
                escalation_reason=final_wu.summary if not ok else "",
                stage_history=hist,
            )
            superseded_ids = {wu.replaces_work_unit_id} if wu.replaces_work_unit_id else set()
            replaced_idx = next(
                (
                    idx
                    for idx, prev in enumerate(in_turn_outcomes)
                    if prev.work_unit.id in superseded_ids
                    or (wu.dag_node_id and prev.work_unit.dag_node_id == wu.dag_node_id)
                ),
                None,
            )
            if replaced_idx is not None:
                in_turn_outcomes[replaced_idx] = new_result
            else:
                in_turn_outcomes.append(new_result)
        wt_status = await self._get_worktree_dirty_summary(task.id)
        return _format_in_turn_wu_result(
            final_wu,
            completed=ok,
            stage_history=hist,
            wt_status=wt_status,
        )

    def _make_troubleshoot_callback(
        self,
        task: Task,
        *,
        default_work_unit: WorkUnit | None = None,
        restrict_to_default: bool = False,
        reason: str = "",
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> Any:
        async def _on_troubleshoot(
            *,
            focus: str = "",
            include_git_diff: bool = True,
            work_unit_id: str = "",
        ) -> str:
            ts_verdict = await self._cost_controller.check_budget(task)
            if not ts_verdict.allowed:
                return f"Budget blocked out-of-DAG troubleshooter: {ts_verdict.reason}"

            target_wu, err_msg = await self._resolve_target_work_unit(
                task.id,
                work_unit_id,
                default_work_unit=default_work_unit,
                restrict_to_default=restrict_to_default,
                action_label="troubleshoot",
                empty_message="No WorkUnits available to troubleshoot in this session.",
            )
            if err_msg or target_wu is None:
                return err_msg or "No WorkUnits available to troubleshoot in this session."

            logs = await self.get_work_unit_logs(target_wu.id)
            diff_section = ""
            if include_git_diff:
                try:
                    raw_diff = await self._worktree.get_git_diff(
                        task.id,
                        sub_repos=(
                            [target_wu.domain]
                            if target_wu.domain in self._config.workspace.sub_repos
                            else None
                        ),
                    )
                    if raw_diff and raw_diff.strip():
                        diff_section = compact_command_output(raw_diff, max_chars=8_000)
                    else:
                        diff_section = "(clean — no uncommitted changes)"
                except Exception as exc:
                    diff_section = f"(unable to read git diff: {exc})"

            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="session_runner",
                    event_type="TROUBLESHOOTER_DISPATCHED",
                    content=f"[{target_wu.id}] Dispatched out-of-DAG troubleshooter"
                    + (f" ({focus})" if focus else ""),
                    metadata={
                        "work_unit_id": target_wu.id,
                        "dag_node_id": target_wu.dag_node_id,
                        "focus": focus,
                    },
                )
            )
            if event_callback is not None:
                event_callback(
                    "TROUBLESHOOTER_DISPATCHED",
                    {
                        "work_unit_id": target_wu.id,
                        "dag_node_id": target_wu.dag_node_id,
                        "focus": focus,
                    },
                )

            effective_reason = reason or target_wu.summary or "Escalated/failed WorkUnit."
            ts_prompt_parts = [
                f"Out-of-DAG troubleshooting request for WorkUnit `{target_wu.id}` "
                f"({target_wu.domain}/{target_wu.target or 'general'}, stage=`{target_wu.current_stage_name or '-'}`).",
                f"Failure / Escalation Reason:\n{effective_reason}",
            ]
            if focus:
                ts_prompt_parts.append(f"Orchestrator Focus:\n{focus}")
            if target_wu.gate_attempts:
                ts_prompt_parts.append(f"Gate Attempts: {target_wu.gate_attempts}")
            if logs:
                ts_prompt_parts.append(f"Curated Logs & Events:\n{logs}")
            if include_git_diff:
                ts_prompt_parts.append(f"Partial Work Git Diff:\n{diff_section}")
            ts_prompt_parts.append(
                "Diagnose the root cause concisely. If you apply a targeted environmental/build fix "
                "in the worktree, state exactly what changed and whether `retry_work_unit` or "
                "`replace_work_unit` should be used next."
            )
            ts_result = await self._invoke_orchestrator_turn(
                task,
                role=AgentRole.TROUBLESHOOTER,
                stage_name="out_of_dag_troubleshooter",
                domain=target_wu.domain,
                prompt="\n\n".join(ts_prompt_parts),
                work_unit=target_wu,
                model_override=model_override,
                conversation_id=None,
                persist_conversation_id=False,
                use_worktree=use_worktree,
                interaction_callback=interaction_callback,
                event_callback=event_callback,
            )
            await self._storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="session_runner",
                    event_type="TROUBLESHOOTER_COMPLETED",
                    content=f"[{target_wu.id}] Troubleshooter finished: {ts_result[:240]}",
                    metadata={
                        "work_unit_id": target_wu.id,
                        "dag_node_id": target_wu.dag_node_id,
                    },
                )
            )
            if event_callback is not None:
                event_callback(
                    "TROUBLESHOOTER_COMPLETED",
                    {
                        "work_unit_id": target_wu.id,
                        "dag_node_id": target_wu.dag_node_id,
                        "content": ts_result[:240],
                    },
                )
            return ts_result

        return _on_troubleshoot

    def _make_retry_callback(
        self,
        task: Task,
        *,
        default_work_unit: WorkUnit | None = None,
        restrict_to_default: bool = False,
        recovery_units: list[WorkUnit] | None = None,
        execute_in_turn: bool = False,
        scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
        executed_in_turn_ids: set[str] | None = None,
        in_turn_outcomes: list[PipelineRunResult] | None = None,
        stage_history: list[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> Any:
        async def _on_retry_work_unit(
            *,
            guidance: str = "",
            from_start: bool = False,
            work_unit_id: str = "",
        ) -> str:
            if execute_in_turn and task.status == TaskStatus.PAUSED_BUDGET:
                return (
                    "PAUSED_BUDGET: Task budget exceeded. Wait for the user to grant "
                    "additional budget before retrying."
                )
            target_wu, err_msg = await self._resolve_target_work_unit(
                task.id,
                work_unit_id,
                default_work_unit=default_work_unit,
                restrict_to_default=restrict_to_default,
                action_label="retry",
                empty_message="No WorkUnits available to retry in this session.",
            )
            if err_msg or target_wu is None:
                return err_msg or "No WorkUnits available to retry in this session."

            next_attempt = await self._next_attempt_for_work_unit(task.id, target_wu)
            clean_guidance = guidance.strip()
            new_prompt = target_wu.prompt
            if clean_guidance and clean_guidance not in new_prompt:
                new_prompt = f"{new_prompt}\n\nRetry guidance: {clean_guidance}"
            retry_wu = WorkUnit(
                id=new_id("wu"),
                task_id=task.id,
                title=target_wu.title,
                domain=target_wu.domain,
                target=target_wu.target,
                pipeline_template=target_wu.pipeline_template,
                complexity=target_wu.complexity,
                skills=list(target_wu.skills),
                prompt=new_prompt,
                current_stage_idx=0 if from_start else target_wu.current_stage_idx,
                current_stage_name="" if from_start else target_wu.current_stage_name,
                gate_attempts={},
                last_file_modified_at=0.0 if from_start else target_wu.last_file_modified_at,
                last_gate_passed_at=0.0 if from_start else target_wu.last_gate_passed_at,
                commit_sha=None,
                status=WorkUnitStatus.PENDING,
                summary="",
                dag_node_id=target_wu.dag_node_id,
                attempt=next_attempt,
                kind="retry",
                replaces_work_unit_id=target_wu.id,
            )
            await self._storage.upsert_work_unit(retry_wu)
            if target_wu.dag_node_id:
                await self._set_dag_node_pending(target_wu.dag_node_id, retry_wu.id)
            await self._emit_work_unit_event(
                task.id,
                retry_wu,
                "WORK_UNIT_RETRY_SCHEDULED",
                f"[{retry_wu.id}] Scheduled retry attempt #{next_attempt} on DAG node "
                f"{target_wu.dag_node_id or '-'} (replaces {target_wu.id})",
                event_callback=event_callback,
            )
            if recovery_units is not None:
                recovery_units.append(retry_wu)
            if execute_in_turn:
                return await self._execute_recovery_in_turn(
                    task,
                    retry_wu,
                    scope_locks=scope_locks,
                    executed_in_turn_ids=executed_in_turn_ids,
                    in_turn_outcomes=in_turn_outcomes,
                    stage_history=stage_history,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=interaction_callback,
                    event_callback=event_callback,
                )
            return (
                f"Scheduled retry WorkUnit {retry_wu.id} (attempt #{next_attempt}, "
                f"from_start={bool(from_start)}) on DAG node {target_wu.dag_node_id or 'standalone'}."
            )

        return _on_retry_work_unit

    def _make_replace_callback(
        self,
        task: Task,
        *,
        default_work_unit: WorkUnit | None = None,
        restrict_to_default: bool = False,
        recovery_units: list[WorkUnit] | None = None,
        execute_in_turn: bool = False,
        scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
        executed_in_turn_ids: set[str] | None = None,
        in_turn_outcomes: list[PipelineRunResult] | None = None,
        stage_history: list[str] | None = None,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> Any:
        async def _on_replace_work_unit(
            *,
            prompt: str,
            title: str = "",
            pipeline_template: str = "",
            complexity: str = "",
            skills: list[str] | None = None,
            work_unit_id: str = "",
        ) -> str:
            if execute_in_turn and task.status == TaskStatus.PAUSED_BUDGET:
                return (
                    "PAUSED_BUDGET: Task budget exceeded. Wait for the user to grant "
                    "additional budget before replacing a WorkUnit."
                )
            clean_prompt = (prompt or "").strip()
            if not clean_prompt:
                return "Error: `replace_work_unit` requires a non-empty `prompt`."
            target_wu, err_msg = await self._resolve_target_work_unit(
                task.id,
                work_unit_id,
                default_work_unit=default_work_unit,
                restrict_to_default=restrict_to_default,
                action_label="replace",
                empty_message="No WorkUnits available to replace in this session.",
            )
            if err_msg or target_wu is None:
                return err_msg or "No WorkUnits available to replace in this session."

            next_attempt = await self._next_attempt_for_work_unit(task.id, target_wu)
            rep_wu = WorkUnit(
                id=new_id("wu"),
                task_id=task.id,
                title=(title or "").strip() or target_wu.title,
                domain=target_wu.domain,
                target=target_wu.target,
                pipeline_template=(pipeline_template or "").strip() or target_wu.pipeline_template,
                complexity=(complexity or "").strip() or target_wu.complexity,
                skills=list(skills) if skills is not None else list(target_wu.skills),
                prompt=clean_prompt,
                status=WorkUnitStatus.PENDING,
                dag_node_id=target_wu.dag_node_id,
                attempt=next_attempt,
                kind="replacement",
                replaces_work_unit_id=target_wu.id,
            )
            await self._storage.upsert_work_unit(rep_wu)
            if target_wu.dag_node_id:
                await self._set_dag_node_pending(target_wu.dag_node_id, rep_wu.id)
            await self._emit_work_unit_event(
                task.id,
                rep_wu,
                "WORK_UNIT_REPLACED",
                f"[{rep_wu.id}] Replaced {target_wu.id} on DAG node "
                f"{target_wu.dag_node_id or '-'} (attempt #{next_attempt})",
                event_callback=event_callback,
            )
            if recovery_units is not None:
                recovery_units.append(rep_wu)
            if execute_in_turn:
                return await self._execute_recovery_in_turn(
                    task,
                    rep_wu,
                    scope_locks=scope_locks,
                    executed_in_turn_ids=executed_in_turn_ids,
                    in_turn_outcomes=in_turn_outcomes,
                    stage_history=stage_history,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    interaction_callback=interaction_callback,
                    event_callback=event_callback,
                )
            return (
                f"Replaced {target_wu.id} with {rep_wu.id} (attempt #{next_attempt}) on DAG node "
                f"{target_wu.dag_node_id or 'standalone'}."
            )

        return _on_replace_work_unit

    async def _run_orchestrator_escalation(
        self,
        task: Task,
        work_unit: WorkUnit,
        reason: str,
        *,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
    ) -> tuple[str, list[WorkUnit], bool]:
        verdict = await self._cost_controller.check_budget(task)
        if not verdict.allowed:
            return reason, [], False

        recovery_units: list[WorkUnit] = []
        resolved_units: list[WorkUnit] = []
        on_dispatch = self._make_dispatch_collector(
            task,
            recovery_units,
            default_complexity=work_unit.complexity,
            default_skills=work_unit.skills,
            event_callback=event_callback,
            default_dag_node_id=work_unit.dag_node_id,
            default_domain=work_unit.domain,
            default_target=work_unit.target,
            replaces_work_unit_id=work_unit.id,
        )
        on_resolve = self._make_resolve_callback(
            task,
            default_work_unit=work_unit,
            restrict_to_default=True,
            resolved_units=resolved_units,
            event_callback=event_callback,
        )
        on_commit_verified = self._make_commit_verified_callback(
            task,
            default_work_unit=work_unit,
            restrict_to_default=True,
            resolved_units=resolved_units,
            event_callback=event_callback,
        )
        on_status = self._make_status_callback(task.id)
        _on_troubleshoot = self._make_troubleshoot_callback(
            task,
            default_work_unit=work_unit,
            restrict_to_default=True,
            reason=reason,
            model_override=model_override,
            use_worktree=use_worktree,
            interaction_callback=interaction_callback,
            event_callback=event_callback,
        )
        _on_retry_work_unit = self._make_retry_callback(
            task,
            default_work_unit=work_unit,
            restrict_to_default=True,
            recovery_units=recovery_units,
            event_callback=event_callback,
        )
        _on_replace_work_unit = self._make_replace_callback(
            task,
            default_work_unit=work_unit,
            restrict_to_default=True,
            recovery_units=recovery_units,
            event_callback=event_callback,
        )

        prompt = (
            f"WorkUnit '{work_unit.title}' ({work_unit.domain}, target={work_unit.target or 'none'}, "
            f"dag_node={work_unit.dag_node_id or 'none'}, attempt={work_unit.attempt}) "
            f"escalated from stage '{work_unit.current_stage_name}'.\n"
            f"Reason: {reason}\n\n"
            f"Decide the next step:\n"
            f"1. If you need deeper diagnosis or want to inspect partial `git diff` / logs, call "
            f"`dispatch_troubleshooter(focus=..., include_git_diff=True)` (out-of-DAG).\n"
            f"2. For retriable/environmental errors, call `retry_work_unit(guidance=..., from_start=...)` "
            f"to retry on the same DAG node.\n"
            f"3. To finish remaining work with an updated prompt while preserving the DAG and downstream "
            f"dependencies, call `replace_work_unit(prompt=...)`.\n"
            f"4. If the WorkUnit escalated because **no file changes are required** (and the worktree is clean), "
            f"confirm and call `resolve_work_unit(summary=...)` to mark it `COMPLETED`.\n"
            f"5. If valid uncommitted edits **already exist in the worktree** for this WorkUnit, call "
            f"`commit_verified_work_unit(summary=..., commit_message=...)` to run domain validation and commit them.\n"
            f"6. If user clarification or manual intervention is genuinely required, do not dispatch "
            f"and instead provide a clear diagnosis and concrete recovery plan."
        )
        text = await self._invoke_orchestrator_turn(
            task,
            role=AgentRole.ORCHESTRATOR,
            stage_name="orchestrator_escalation",
            domain=work_unit.domain,
            prompt=prompt,
            work_unit=work_unit,
            dispatch_callback=on_dispatch,
            troubleshoot_callback=_on_troubleshoot,
            retry_work_unit_callback=_on_retry_work_unit,
            replace_work_unit_callback=_on_replace_work_unit,
            resolve_callback=on_resolve,
            commit_verified_callback=on_commit_verified,
            status_callback=on_status,
            model_override=model_override,
            thinking_level_override="high" if model_override is None else None,
            conversation_id=None,
            persist_conversation_id=False,
            use_worktree=use_worktree,
            interaction_callback=interaction_callback,
            event_callback=event_callback,
        )
        return text, recovery_units, bool(resolved_units)

    async def _finalize_task_status(
        self,
        task: Task,
        outcomes: Sequence[PipelineRunResult],
        summary: str,
        *,
        coordinator_report: dict[str, Any] | None = None,
        halted_reasons: Sequence[dict[str, str]] = (),
    ) -> None:
        all_work_units = await self._storage.list_work_units(task.id)
        all_dag_nodes = await self._storage.list_dag_nodes(task.id)
        incomplete_nodes = _incomplete_dag_nodes(all_dag_nodes, all_work_units)
        is_worktree_session = bool(
            task.worktree_path
            and Path(task.worktree_path).resolve()
            != self._config.workspace.workspace_root.resolve()
        )
        git_check = _empty_git_check()
        push_results: list[dict[str, Any]] = []

        if task.status in {
            TaskStatus.PAUSED_BUDGET,
            TaskStatus.PAUSED,
            TaskStatus.CANCELLED,
        }:
            if task.status == TaskStatus.PAUSED_BUDGET:
                task.error_message = summary
        elif halted_reasons and not outcomes:
            # Orchestrator turn halted early (e.g. MAX_TOOL_CALLS_EXCEEDED) before dispatching work.
            # Never silently mark as COMPLETED.
            halt_blockers = [
                f"{h.get('role', 'agent')} halted ({h.get('stop_reason', 'UNKNOWN')})"
                for h in halted_reasons
            ]
            task.status = TaskStatus.BLOCKED
            task.review_summary = summary[:2000]
            task.error_message = (
                "Execution halted before work could be dispatched: "
                + "; ".join(halt_blockers[:4])
            )
            task.completion_report = await self._build_completion_report(
                task,
                summary=summary,
                work_units=all_work_units,
                git_check=git_check,
                push_results=push_results,
                coordinator_report=coordinator_report,
                blockers=halt_blockers,
            )
        elif not outcomes or all(o.completed for o in outcomes):
            should_check_git = is_worktree_session and (
                bool(outcomes) or bool(all_work_units) or bool(coordinator_report)
            )
            if should_check_git:
                git_check, push_results = await self._verify_and_push_worktree(
                    task.id, auto_push=False
                )

            has_committed_or_dirty = bool(git_check.get("has_changes")) or any(
                bool(o.work_unit.commit_sha) for o in outcomes
            )
            if not has_committed_or_dirty and outcomes and is_worktree_session:
                try:
                    diffs = await self._worktree.get_structured_diff(task.id)
                    has_committed_or_dirty = any(
                        bool(d.get("has_changes")) for d in diffs
                    )
                except Exception:
                    has_committed_or_dirty = False

            blockers: list[str] = _non_push_git_blockers(git_check)
            if outcomes or coordinator_report or all_dag_nodes:
                blockers.extend(
                    _collect_incomplete_blockers(incomplete_nodes, all_work_units)
                )

            persisted_prs = await self._load_and_backfill_session_prs(
                task,
                extra_prs=(coordinator_report or {}).get("pull_requests") or (),
            )
            _, pending_approval = _find_pending_approval_repos(
                git_check, [p.to_dict() for p in persisted_prs]
            )
            awaiting_change_approval = False

            if blockers and (outcomes or has_committed_or_dirty or coordinator_report or incomplete_nodes):
                # Hard completion gate: never mark COMPLETED or READY_FOR_REVIEW while dirty files,
                # unfinished WorkUnits, or incomplete DAG nodes remain.
                task.status = TaskStatus.BLOCKED
                task.review_summary = summary[:2000]
                task.error_message = (
                    "Completion blocked until all DAG nodes and changes are completed and committed: "
                    + "; ".join(blockers[:4])
                )
            elif pending_approval:
                # Mandatory review gate: any session with local commits awaiting push/PR
                # transitions to READY_FOR_REVIEW until the user approves in the Review drawer.
                task.status = TaskStatus.READY_FOR_REVIEW
                task.review_summary = summary[:1000]
                task.error_message = None
                awaiting_change_approval = True
            elif not outcomes and not all_work_units and not all_dag_nodes and not coordinator_report and not has_committed_or_dirty:
                # Conversational / Q&A / open planning turn without WorkUnit execution or explicit completion.
                task.status = TaskStatus.IDLE
                task.review_summary = summary[:1000]
                task.error_message = None
            else:
                task.status = TaskStatus.COMPLETED
                task.review_summary = summary[:1000]
                task.error_message = None

            if all_work_units or all_dag_nodes or has_committed_or_dirty or coordinator_report:
                task.completion_report = await self._build_completion_report(
                    task,
                    summary=summary,
                    work_units=all_work_units,
                    git_check=git_check,
                    push_results=push_results,
                    coordinator_report=coordinator_report,
                    blockers=blockers,
                    pull_requests=[p.to_dict() for p in persisted_prs],
                    awaiting_change_approval=awaiting_change_approval,
                )
        else:
            task.status = TaskStatus.FAILED
            task.error_message = summary[:1000]
            if is_worktree_session:
                git_check, _ = await self._verify_and_push_worktree(
                    task.id, auto_push=False
                )
            blockers = list(git_check.get("blockers") or [])
            blockers.extend(
                _collect_incomplete_blockers(
                    incomplete_nodes,
                    all_work_units,
                    require_non_completed_wu=True,
                )
            )
            task.completion_report = await self._build_completion_report(
                task,
                summary=summary,
                work_units=all_work_units,
                git_check=git_check,
                push_results=push_results,
                coordinator_report=coordinator_report,
                blockers=blockers,
            )

        task.updated_at = utcnow_iso()
        await self._storage.upsert_task(task)
        await self._storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="session_runner",
                event_type=f"TASK_{task.status.value}",
                content=summary[:500],
                metadata={
                    "status": task.status.value,
                    "git_ok": bool(git_check.get("ok", True)),
                    "push_results": push_results,
                },
            )
        )

    async def approve_session(self, task_id: str) -> Task:
        """Approve a session in READY_FOR_REVIEW, push commits, create PRs, and mark COMPLETED."""
        task = await self.resolve_session(task_id)
        if task.status != TaskStatus.READY_FOR_REVIEW:
            raise RuntimeError(
                f"Session '{task.id}' is not ready for review (status: {task.status.value})."
            )

        existing_report = dict(task.completion_report or {})

        async def _fail_approval(err_msg: str) -> None:
            updated_report = dict(existing_report)
            updated_report["approval_error"] = err_msg
            updated_report["awaiting_change_approval"] = True
            updated_report["status"] = TaskStatus.READY_FOR_REVIEW.value
            task.completion_report = updated_report
            task.status = TaskStatus.READY_FOR_REVIEW
            task.updated_at = utcnow_iso()
            await self._storage.upsert_task(task)
            raise ApprovalError(err_msg)

        git_check, _ = await self._verify_and_push_worktree(task.id, auto_push=False)
        non_push_blockers = _non_push_git_blockers(git_check)
        if non_push_blockers:
            await _fail_approval(
                "Cannot approve while uncommitted or blocked git state remains: "
                + "; ".join(non_push_blockers[:4])
            )

        git_check, push_results = await self._verify_and_push_worktree(
            task.id, auto_push=True
        )
        if git_check.get("blockers"):
            await _fail_approval(
                "Failed to push session branch: "
                + "; ".join(str(b) for b in git_check["blockers"][:4])
            )

        persisted_prs = await self._load_and_backfill_session_prs(
            task, extra_prs=existing_report.get("pull_requests") or ()
        )
        pr_dicts = [p.to_dict() for p in persisted_prs]
        _, pending_approval = _find_pending_approval_repos(
            git_check, pr_dicts
        )

        report_holder: dict[str, Any] = {
            "summary": str(
                existing_report.get("summary") or task.review_summary or ""
            ).strip(),
            "highlights": list(existing_report.get("highlights") or ()),
            "follow_ups": list(existing_report.get("follow_ups") or ()),
            "pull_requests": list(pr_dicts),
        }

        if pending_approval:
            summary_body = report_holder["summary"] or f"Wintermute session {task.id}"
            raw_title = (
                (task.title or "").strip()
                or (summary_body.splitlines()[0].strip() if summary_body else "")
                or f"Wintermute session {task.id}"
            )
            pr_title = raw_title[:72] if len(raw_title) > 72 else raw_title
            pr_body = summary_body
            if report_holder["highlights"]:
                pr_body += "\n\n### Highlights\n" + "\n".join(
                    f"- {h}" for h in report_holder["highlights"]
                )
            create_pr_cb = self._make_create_pr_callback(
                task, report_holder=report_holder
            )
            pr_result = await create_pr_cb(
                title=pr_title,
                body=pr_body,
                base="main",
            )
            updated_prs = await self._load_and_backfill_session_prs(
                task, extra_prs=report_holder.get("pull_requests") or ()
            )
            pr_dicts = [p.to_dict() for p in updated_prs]
            existing_report["pull_requests"] = pr_dicts
            if pr_dicts:
                existing_report["pr_url"] = str(pr_dicts[0].get("url") or "")
            _, still_pending = _find_pending_approval_repos(git_check, pr_dicts)
            if still_pending:
                await _fail_approval(
                    pr_result
                    or "Pull request creation did not complete for all modified repositories."
                )

        all_wus = await self._storage.list_work_units(task.id)
        task.status = TaskStatus.COMPLETED
        task.error_message = None
        summary_text = (
            report_holder["summary"]
            or task.review_summary
            or "Session changes approved and landed."
        )
        task.completion_report = await self._build_completion_report(
            task,
            summary=summary_text,
            work_units=all_wus,
            git_check=git_check,
            push_results=push_results,
            coordinator_report={
                "summary": report_holder["summary"],
                "highlights": report_holder["highlights"],
                "follow_ups": report_holder["follow_ups"],
            }
            if report_holder["summary"] or report_holder["highlights"]
            else None,
            pull_requests=pr_dicts,
            awaiting_change_approval=False,
        )
        if isinstance(task.completion_report, dict):
            task.completion_report.pop("approval_error", None)
        task.updated_at = utcnow_iso()
        await self._storage.upsert_task(task)

        pr_links = ", ".join(
            str(p.get("url")) for p in pr_dicts if isinstance(p, dict) and p.get("url")
        )
        confirm_msg = (
            f"Changes approved, pushed to `{task.branch_name or f'wintermute/{task.id}'}`, "
            f"and Pull Request(s) created: {pr_links}"
            if pr_links
            else "Changes approved and session marked completed."
        )
        await self._storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="session_runner",
                event_type="TASK_COMPLETED",
                content=confirm_msg[:500],
                metadata={
                    "status": TaskStatus.COMPLETED.value,
                    "approved": True,
                    "pull_requests": pr_dicts,
                    "push_results": push_results,
                },
            )
        )
        await self._storage.append_task_message(
            TaskMessage(
                id=new_id("msg"),
                task_id=task.id,
                sender="assistant",
                content=confirm_msg,
            )
        )
        return task

    async def request_changes(self, task_id: str, feedback: str) -> Task:
        """Record review feedback on a session so it continues iterating in its worktree."""
        clean_feedback = feedback.strip()
        if not clean_feedback:
            raise ValueError("Review feedback cannot be empty.")
        task = await self.resolve_session(task_id)
        await self._storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="session_runner",
                event_type="REVIEW_CHANGES_REQUESTED",
                content=clean_feedback[:500],
                metadata={"feedback": clean_feedback},
            )
        )
        task.updated_at = utcnow_iso()
        await self._storage.upsert_task(task)
        return task

    async def get_work_unit_logs(self, work_unit_id: str) -> str:
        """Fetch compacted build logs (pkg::logs) and/or stage events & runs for a WorkUnit."""
        wu = await self._storage.get_work_unit(work_unit_id)
        if wu is None:
            raise KeyError(f"WorkUnit '{work_unit_id}' not found")

        sections: list[str] = []
        if wu.domain == "packages" and wu.target:
            ok, raw = await self._just_tools.run_validator(
                "pkg::logs",
                task_id=wu.task_id,
                domain=wu.domain,
                target=wu.target,
                work_unit_id=wu.id,
            )
            cleaned = raw.strip()
            if (
                ok
                and cleaned
                and "not found in rig schema" not in cleaned
                and "not found in justfiles" not in cleaned
                and "No build logs found" not in cleaned
            ):
                sections.append(compact_command_output(cleaned, max_chars=12_000))

        events = await self._storage.list_events(wu.task_id, limit=2000)
        matching = [
            f"[{e.timestamp}] {e.event_type}: {e.content}"
            for e in events
            if (e.metadata or {}).get("work_unit_id") == wu.id
        ]
        if matching:
            sections.append("\n".join(matching[-50:]))

        if not sections:
            runs = await self._storage.list_subagent_runs(wu.task_id)
            wu_runs = [
                f"[{r.started_at}] {r.role.value} ({r.model_id or r.model_alias}) {r.status}: {(r.summary or '').splitlines()[0][:200]}"
                for r in runs
                if r.work_unit_id == wu.id
            ]
            if wu_runs:
                sections.append("\n".join(wu_runs[-20:]))

        if sections:
            return compact_command_output("\n\n".join(sections), max_chars=16_000)
        return wu.summary or "No logs recorded."

    async def _unblock_budget_paused_work_units(self, task_id: str) -> None:
        work_units = await self._storage.list_work_units(task_id)
        for wu in work_units:
            if wu.status in {"BLOCKED_BUDGET", "PAUSED_BUDGET"}:
                wu.status = "PENDING"
                await self._storage.upsert_work_unit(wu)

    async def grant_task_budget(
        self, task_id: str, extra_usd: float
    ) -> Task:
        """Grant forward-looking USD budget to a task and unpause blocked work units."""
        task = await self._cost_controller.grant_budget(
            task_id=task_id,
            additional_usd=extra_usd,
            scope=BudgetScope.FORWARD_LOOKING,
        )
        await self._unblock_budget_paused_work_units(task_id)
        return task

    async def update_daily_budget(
        self,
        amount: float,
        *,
        additive: bool = False,
        task_id: str | None = None,
    ) -> tuple[float, Task | None]:
        """Set or increase the daily USD ceiling and unpause a budget-paused task if present."""
        new_limit = await self._cost_controller.set_daily_limit(amount, additive=additive)
        task: Task | None = None
        if task_id:
            task = await self._storage.get_task(task_id)
            if task is not None and task.status == TaskStatus.PAUSED_BUDGET:
                task.status = TaskStatus.RUNNING
                task.updated_at = utcnow_iso()
                await self._storage.upsert_task(task)
                await self._unblock_budget_paused_work_units(task.id)
        return new_limit, task

    async def get_task_cost_breakdown(self, task_id: str) -> tuple[float, TokenUsage, dict[str, float]]:
        """Return (total_usd, token_usage, per_role_usd) for a task."""
        total_usd, usage, per_role, _, _ = await self.get_task_detailed_cost_breakdown(task_id)
        return total_usd, usage, per_role

    async def get_task_detailed_cost_breakdown(
        self, task_id: str
    ) -> tuple[
        float,
        TokenUsage,
        dict[str, float],
        dict[str, tuple[float, int]],
        tuple[float, int],
    ]:
        """Return (total_usd, token_usage, per_role_usd, per_wu_usd_tokens, orchestration_usd_tokens)."""
        total_usd = await self._storage.get_task_usd_spent(task_id)
        usage = await self._storage.get_task_token_usage(task_id)
        runs = await self._storage.list_subagent_runs(task_id)
        per_role: dict[str, float] = {}
        per_wu: dict[str, tuple[float, int]] = {}
        orch_usd = 0.0
        orch_tokens = 0
        for run in runs:
            per_role[run.role.value] = per_role.get(run.role.value, 0.0) + run.usd_cost
            if run.work_unit_id:
                prev_usd, prev_tokens = per_wu.get(run.work_unit_id, (0.0, 0))
                per_wu[run.work_unit_id] = (
                    prev_usd + run.usd_cost,
                    prev_tokens + run.total_tokens,
                )
            else:
                orch_usd += run.usd_cost
                orch_tokens += run.total_tokens
        return total_usd, usage, per_role, per_wu, (orch_usd, orch_tokens)

    def has_sdk_session(self, conversation_id: str | None) -> bool:
        """Return True when the Antigravity SDK session DB exists on disk."""
        if not conversation_id:
            return False
        return (self._config.workspace.sessions_dir / f"{conversation_id}.db").is_file()

    async def resolve_session(self, selector: str) -> Task:
        """Resolve a session Task by exact ID, unique prefix, `#N` / 1-based index, or `latest`."""
        cleaned = selector.strip()
        if not cleaned:
            raise KeyError("Session selector cannot be empty.")

        lowered = cleaned.lower()
        tasks = await self._storage.list_tasks()
        if not tasks:
            raise KeyError("No stored sessions found.")

        if lowered in {"latest", "last"}:
            return tasks[0]

        is_explicit_index = cleaned.startswith("#")
        index_token = cleaned[1:] if is_explicit_index else cleaned
        if index_token.isdigit():
            idx = int(index_token)
            if 1 <= idx <= len(tasks):
                return tasks[idx - 1]
            if is_explicit_index:
                raise KeyError(f"Session index #{idx} out of range (1..{len(tasks)}).")

        exact = await self._storage.get_task(cleaned)
        if exact is not None:
            return exact

        matches = [
            t
            for t in tasks
            if t.id.startswith(cleaned)
            or t.id.removeprefix("session_").startswith(cleaned)
            or t.id.removeprefix("task_").startswith(cleaned)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ids = ", ".join(m.id for m in matches[:5])
            raise KeyError(f"Ambiguous session prefix '{cleaned}'. Matches: {ids}")
        raise KeyError(f"Session '{cleaned}' not found.")

    async def list_sessions(
        self, *, status: TaskStatus | None = None, limit: int = 20
    ) -> list[SessionSummary]:
        """List stored sessions ordered most-recently-updated first with aggregate counts."""
        tasks = await self._storage.list_tasks(status=status, limit=limit)
        stats = await self._storage.get_session_stats([t.id for t in tasks])
        summaries: list[SessionSummary] = []
        for task in tasks:
            msg_count, wu_count, total_usd = stats.get(task.id, (0, 0, 0.0))
            summaries.append(
                SessionSummary(
                    task=task,
                    message_count=msg_count,
                    work_unit_count=wu_count,
                    total_usd=total_usd,
                    has_sdk_session=self.has_sdk_session(task.conversation_id),
                )
            )
        return summaries

    async def get_session_overview(
        self, selector: str | None = None, *, message_limit: int = 200
    ) -> tuple[Task, list[WorkUnit], list[TaskMessage], float]:
        """Return (task, work_units, messages, total_usd) for a resolved session."""
        task = await self.resolve_session(selector or "latest")
        wus = await self._storage.list_work_units(task.id)
        msgs = await self._storage.list_task_messages(task.id, limit=message_limit)
        total_usd = await self._storage.get_task_usd_spent(task.id)
        return task, wus, msgs, total_usd

    async def rename_session(self, selector: str, title: str) -> Task:
        """Update a stored session's title and updated_at timestamp."""
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Session title cannot be empty.")
        task = await self.resolve_session(selector)
        task.title = clean_title[:120]
        task.updated_at = utcnow_iso()
        await self._storage.upsert_task(task)
        return task

    async def check_no_open_pull_requests(self, task_id: str) -> None:
        """Raise OpenPullRequestsError(ValueError) if any linked PR for task_id is open (except CANCELLED sessions)."""
        task = await self._storage.get_task(task_id)
        if task is not None and task.status == TaskStatus.CANCELLED:
            return
        prs = await self._storage.list_session_pull_requests(task_id)
        open_prs = [pr for pr in prs if pr.state == "open"]
        if open_prs:
            labels = ", ".join(
                (
                    f"{pr.repo}#{pr.number}"
                    if pr.repo and pr.number
                    else (f"#{pr.number}" if pr.number else pr.url)
                )
                for pr in open_prs
            )
            raise OpenPullRequestsError(
                f"Cannot delete session while pull request(s) remain open: {labels}. "
                "Merge or close all linked PRs first."
            )

    async def delete_session(
        self, selector: str, *, cleanup_worktree: bool = True
    ) -> Task:
        """Delete a stored session, its SQLite records, SDK session files, and optional worktree."""
        task = await self.resolve_session(selector)
        await self.check_no_open_pull_requests(task.id)
        if task.conversation_id:
            sess_dir = self._config.workspace.sessions_dir
            for ext in ("db", "db-wal", "db-shm"):
                cand = sess_dir / f"{task.conversation_id}.{ext}"
                if cand.exists():
                    cand.unlink(missing_ok=True)
        if cleanup_worktree and task.worktree_path:
            try:
                prs = await self._storage.list_session_pull_requests(task.id)
                has_open_prs = any(pr.state == "open" for pr in prs)
                sig = inspect.signature(self._worktree.cleanup_worktree)
                supports_remote_flag = "delete_remote_branch" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
                if has_open_prs and supports_remote_flag:
                    await self._worktree.cleanup_worktree(
                        task.id, delete_remote_branch=False
                    )
                else:
                    await self._worktree.cleanup_worktree(task.id)
            except Exception:
                pass
        delete_task_attachments_dir(self._config.workspace.app_data_dir, task.id)
        await self._storage.delete_task(task.id)
        return task

    async def reset_current_month_budget(
        self,
        *,
        month_prefix: str | None = None,
        task_id: str | None = None,
    ) -> tuple[dict[str, Any], Task | None]:
        """Forget all current-month expenses and extra budgets, returning summary and refreshed task."""
        summary = await self._cost_controller.reset_current_month_budget(month_prefix)
        refreshed_task: Task | None = None
        if task_id:
            refreshed_task = await self._storage.get_task(task_id)
        return summary, refreshed_task

