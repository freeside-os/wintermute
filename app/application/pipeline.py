"""Pluggable Stage-Gate WorkUnit Pipeline Engine."""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.application.cost_service import CostController
from app.application.knowledge_service import KnowledgeService
from app.application.ports import (
    AgentHarnessPort,
    EventCallback,
    InteractionCallback,
    JustToolProviderPort,
    StoragePort,
    WorktreePort,
)
from app.bootstrap.config import WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    telemetry_context,
    wintermute_metrics,
)
from app.domain.dag import (
    has_dirty_files_in_diff,
    scope_for_work_unit,
    scope_matches_path,
)
from app.domain.models import (
    HALT_STOP_REASONS,
    AgentRole,
    Attachment,
    PipelineTemplate,
    StageKind,
    StageSpec,
    SubagentRun,
    Task,
    TaskEvent,
    TaskStatus,
    TurnDisposition,
    WorkUnit,
    WorkUnitStatus,
    classify_stop_reason,
    new_id,
    utcnow_iso,
)
from app.domain.text_compaction import compact_command_output, compact_diff_output
from app.domain.work_unit_state_machine import WorkUnitOutcomeKind

try:
    import pydantic as _pydantic

    class ReviewVerdict(_pydantic.BaseModel):
        """Structured verdict returned by reviewer stages."""

        approved: bool
        summary: str
        issues: list[str] = _pydantic.Field(default_factory=list)
except ImportError:
    ReviewVerdict = None  # type: ignore[assignment,misc]

_HALT_STOP_REASONS = HALT_STOP_REASONS
_PKG_LOGS_VALIDATOR = "utils pkg logs"
_MISSING_RECIPE_MARKER = "not found in rig schema"
_WRITE_TESTS_STAGE_NAME = "write_tests"


@dataclass(slots=True)
class PipelineRunResult:
    completed: bool
    work_unit: WorkUnit
    escalated_to_tech_lead: bool = False
    escalation_reason: str = ""
    stage_history: list[str] = field(default_factory=list)
    outcome: WorkUnitOutcomeKind = WorkUnitOutcomeKind.COMPLETED


_GATE_ERR_RE = re.compile(
    r"\b(?:error|fail(?:ed|ure)?|missing|invalid|denied|exception|traceback|not found|exit)\b",
    re.IGNORECASE,
)


def _is_trivial_summary(text: str) -> bool:
    """Return True for empty or boilerplate responses such as `LGTM`."""
    cleaned = text.strip().rstrip(".!").lower()
    return cleaned in {"", "lgtm", "ok", "done", "no changes needed", "no edits needed"}


def _extract_review_verdict(structured_output: Any) -> tuple[bool, str, list[str]] | None:
    """Extract `(approved, summary, issues)` from a reviewer stage's structured output."""
    if isinstance(structured_output, dict) and "approved" in structured_output:
        approved = bool(structured_output.get("approved"))
        summary = str(structured_output.get("summary") or "").strip()
        raw_issues = structured_output.get("issues") or []
        issues = [str(item).strip() for item in raw_issues if str(item).strip()]
        return approved, summary, issues
    if structured_output is not None and hasattr(structured_output, "approved"):
        approved = bool(structured_output.approved)
        summary = str(getattr(structured_output, "summary", "") or "").strip()
        raw_issues = getattr(structured_output, "issues", ()) or ()
        issues = [str(item).strip() for item in raw_issues if str(item).strip()]
        return approved, summary, issues
    return None


def _format_review_feedback(summary: str, issues: list[str], fallback_text: str = "") -> str:
    """Format reviewer verdict summary and issues into actionable feedback for the coder."""
    parts: list[str] = []
    if summary and not _is_trivial_summary(summary):
        parts.append(f"Summary: {summary}")
    if issues:
        bullet_lines = "\n".join(f"- {issue}" for issue in issues)
        parts.append(f"Requested Changes:\n{bullet_lines}")
    if not parts and fallback_text.strip():
        parts.append(fallback_text.strip())
    return "\n\n".join(parts)


def _is_test_file_path(rel_path: str) -> bool:
    """Return True when *rel_path* (relative to workspace or sub-repo) is a test file or test fixture."""
    parts = [p for p in Path(rel_path).parts if p and p != "."]
    if not parts:
        return False
    if any(p in {"tests", "test", "__tests__", "benches"} for p in parts[:-1]):
        return True
    fname = parts[-1].lower()
    if fname == "conftest.py":
        return True
    if fname.startswith("test_") or fname.endswith(
        ("_test.py", "_tests.py", "_test.rs", "_tests.rs", ".spec.js", ".test.js", ".spec.ts", ".test.ts")
    ):
        return True
    return False


_has_dirty_files_in_diff = has_dirty_files_in_diff


def _summarize_gate_failure(gate_report: str, max_chars: int = 200) -> str:
    """Extract up to 2 concise error lines from a failed gate report."""
    lines = [
        " ".join(ln.split())
        for ln in gate_report.splitlines()
        if ln.strip() and not ln.lstrip().startswith(("$ just ", "$ rig "))
    ]
    if not lines:
        return ""
    matched = [ln for ln in lines if _GATE_ERR_RE.search(ln)]
    picked = (matched or lines)[-2:]
    joined = " | ".join(picked)
    if len(joined) <= max_chars:
        return joined
    return f"{joined[: max_chars - 1].rstrip()}…"


@dataclass(slots=True)
class WorkUnitPipelineEngine:
    config: WintermuteConfig
    storage: StoragePort
    harness: AgentHarnessPort
    worktree: WorktreePort
    just_tools: JustToolProviderPort
    cost_controller: CostController
    knowledge: KnowledgeService | None = None

    def resolve_template(self, work_unit: WorkUnit) -> PipelineTemplate:
        return self.config.resolve_template_for_domain(
            work_unit.domain, override=work_unit.pipeline_template or None
        )

    def resolve_role(self, stage: StageSpec, work_unit: WorkUnit) -> AgentRole:
        raw_role = stage.role or "coder"
        if raw_role == "coder":
            if (
                work_unit.domain == "docs"
                and AgentRole.DOC_WRITER.value in self.config.agents
            ):
                return AgentRole.DOC_WRITER
            return (
                AgentRole.SENIOR_CODER
                if work_unit.complexity == "complex"
                else AgentRole.JUNIOR_CODER
            )
        return AgentRole(raw_role)

    def resolve_validators(self, stage: StageSpec, work_unit: WorkUnit) -> list[str]:
        resolved: list[str] = []
        for v in stage.validators:
            if v == "@domain_test":
                targets = self.config.pipeline.domain_test_targets.get(
                    work_unit.domain, ()
                )
                resolved.extend(targets)
            elif v == "@domain_verify":
                resolved.extend(
                    self.config.pipeline.verification_validators_for(work_unit.domain)
                )
            else:
                resolved.append(v)
        return resolved

    async def _emit(
        self,
        task_id: str,
        event_type: str,
        content: str,
        metadata: dict | None = None,
        *,
        event_callback: EventCallback | None = None,
    ) -> None:
        payload = metadata or {}
        await self.storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task_id,
                source="pipeline_engine",
                event_type=event_type,
                content=content,
                metadata=payload,
            )
        )
        if event_callback is not None:
            event_callback(event_type, {"content": content, **payload})

    async def _get_latest_mtime(
        self, task_id: str, *, domain: str | None = None, target: str | None = None
    ) -> float:
        sig = inspect.signature(self.worktree.get_latest_mtime)
        if "target" in sig.parameters:
            return await self.worktree.get_latest_mtime(
                task_id, domain=domain, target=target
            )
        return await self.worktree.get_latest_mtime(task_id, domain=domain)

    async def _has_uncommitted_target_edits(
        self, task_id: str, work_unit: WorkUnit
    ) -> bool:
        """Return True if uncommitted edits already exist in the worktree for `work_unit`."""
        if work_unit.last_file_modified_at > 0:
            return True
        if work_unit.domain not in self.config.workspace.sub_repos:
            return False
        try:
            diff_text = await self.worktree.get_git_diff(
                task_id, sub_repos=[work_unit.domain]
            )
        except Exception:
            return False
        return _has_dirty_files_in_diff(
            diff_text, domain=work_unit.domain, target=work_unit.target
        )

    async def _get_git_diff_scoped(self, task_id: str, work_unit: WorkUnit) -> str:
        """Fetch git diff scoped to the WorkUnit's repository and pathspecs when supported."""
        scope = scope_for_work_unit(work_unit)
        sub_repos = (
            [scope.repo]
            if scope.repo in self.config.workspace.sub_repos
            else None
        )
        params = inspect.signature(self.worktree.get_git_diff).parameters
        kwargs: dict[str, Any] = {"sub_repos": sub_repos}
        if "target" in params:
            kwargs["target"] = work_unit.target
        if "pathspecs" in params:
            kwargs["pathspecs"] = scope.pathspecs
        return await self.worktree.get_git_diff(task_id, **kwargs)

    async def _get_scoped_fingerprint(self, task_id: str, work_unit: WorkUnit) -> str:
        """Return the scoped worktree content fingerprint, or '' if unsupported."""
        if not hasattr(self.worktree, "get_scoped_fingerprint"):
            return ""
        scope = scope_for_work_unit(work_unit)
        return await self.worktree.get_scoped_fingerprint(
            task_id,
            work_unit.domain,
            target=work_unit.target,
            pathspecs=scope.pathspecs,
        )

    def _compute_resume_stage_idx(
        self,
        template: PipelineTemplate,
        work_unit: WorkUnit,
        current_fp: str,
    ) -> int:
        """Compute the safe stage index to resume from, respecting failure-only stages and gate attestations."""
        idx = max(0, min(work_unit.current_stage_idx, len(template.stages) - 1))
        if template.stages[idx].run_only_on_failure:
            target_name = template.stages[idx].name
            matched_gate: int | None = None
            nearest_gate: int | None = None
            for g_idx in range(idx - 1, -1, -1):
                st = template.stages[g_idx]
                if st.kind == StageKind.GATE:
                    if nearest_gate is None:
                        nearest_gate = g_idx
                    if st.on_fail_goto == target_name:
                        matched_gate = g_idx
                        break
            if matched_gate is not None:
                idx = matched_gate
            elif nearest_gate is not None:
                idx = nearest_gate
            else:
                idx = 0
        if current_fp:
            for g_idx in range(idx):
                st = template.stages[g_idx]
                if st.kind == StageKind.GATE:
                    if work_unit.gate_attestations.get(st.name) != current_fp:
                        idx = g_idx
                        break
        return idx

    async def _commit_changes(
        self,
        task_id: str,
        message: str,
        *,
        sub_repos: list[str] | None = None,
        target: str | None = None,
    ) -> str | None:
        sig = inspect.signature(self.worktree.commit_changes)
        if "target" in sig.parameters:
            return await self.worktree.commit_changes(
                task_id, message, sub_repos=sub_repos, target=target
            )
        return await self.worktree.commit_changes(
            task_id, message, sub_repos=sub_repos
        )

    async def _build_stage_prompt(
        self,
        *,
        task: Task,
        work_unit: WorkUnit,
        stage: StageSpec,
        last_failure_output: str,
        review_feedback: str = "",
    ) -> str:
        # Place static stage and skill instructions before per-WorkUnit identifiers
        # so parallel WorkUnits share a maximal cacheable prompt prefix.
        sections: list[str] = [
            f"Pipeline Stage: {stage.name}",
        ]
        if stage.instruction_hint:
            sections.append(f"Stage Instructions: {stage.instruction_hint}")
        if work_unit.skills:
            active_skills = self.config.resolve_skills_for_stage(
                explicit_skills=work_unit.skills,
            )
            rendered = "\n\n".join(
                f"### Skill: {s.name}\n{s.instructions}"
                for s in active_skills
                if s.instructions
            )
            if rendered:
                sections.append(f"Active Skill Instructions:\n{rendered}")
        sections.append(f"Task: {task.title}")
        sections.append(
            f"Work Unit: {work_unit.title} (domain={work_unit.domain}, target={work_unit.target or 'N/A'})"
        )
        base_prompt = work_unit.prompt or task.prompt
        if base_prompt:
            sections.append(f"Objective:\n{base_prompt}")

        if self.knowledge is not None and not stage.read_only:
            prime_limit = (
                min(2, self.config.memory.auto_prime_limit)
                if work_unit.complexity == "simple"
                else self.config.memory.auto_prime_limit
            )
            primed = await self.knowledge.prime_context(
                domain=work_unit.domain,
                target=work_unit.target,
                query=f"{work_unit.target or ''} {last_failure_output or base_prompt}",
                limit=prime_limit,
            )
            if primed:
                sections.append(primed)

        if stage.pass_git_diff:
            diff_text = await self._get_git_diff_scoped(task.id, work_unit)
            compacted_diff = compact_diff_output(diff_text, max_chars=24_000)
            sections.append(
                f"Git Diff to Review:\n```diff\n{compacted_diff or '(no diff)'}\n```"
            )

        if (
            review_feedback
            and stage.kind == StageKind.AGENT
            and stage.role != AgentRole.REVIEWER.value
        ):
            compacted_review = compact_command_output(review_feedback, max_chars=12_000)
            sections.append(
                "Reviewer Comments to Address:\n"
                "The read-only reviewer requested the following changes on your diff. "
                "Address every item below and ensure all checks pass:\n"
                f"{compacted_review}"
            )

        if last_failure_output and (stage.attach_build_logs or stage.kind == StageKind.AGENT):
            compacted_failure = compact_command_output(
                last_failure_output, max_chars=12_000
            )
            sections.append(f"Previous Validation/Gate Failure Output:\n{compacted_failure}")

        if stage.attach_build_logs and work_unit.domain == "packages" and work_unit.target:
            _, logs_output = await self.just_tools.run_validator(
                _PKG_LOGS_VALIDATOR,
                task_id=task.id,
                domain=work_unit.domain,
                target=work_unit.target,
            )
            cleaned_logs = logs_output.strip()
            if cleaned_logs and _MISSING_RECIPE_MARKER not in cleaned_logs:
                compacted_logs = compact_command_output(cleaned_logs, max_chars=12_000)
                sections.append(
                    f"Extracted Package Build Logs ({work_unit.target}):\n{compacted_logs}"
                )

        return "\n\n".join(sections)

    @staticmethod
    def _set_stage_span_attributes(
        span: Any,
        task_id: str,
        work_unit: WorkUnit,
        stage: StageSpec,
        *,
        role: AgentRole | None = None,
    ) -> None:
        span.set_attribute("wintermute.task_id", task_id)
        span.set_attribute("wintermute.work_unit_id", work_unit.id)
        span.set_attribute("wintermute.stage", stage.name)
        span.set_attribute("wintermute.stage.kind", stage.kind.value)
        if role is not None:
            span.set_attribute("wintermute.role", role.value)
        span.set_attribute("wintermute.domain", work_unit.domain)

    async def execute_work_unit(
        self,
        task: Task,
        work_unit: WorkUnit,
        *,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> PipelineRunResult:
        tracer = get_tracer()
        with telemetry_context(session_id=task.id), tracer.start_as_current_span("wintermute.work_unit") as span:
            span.set_attribute("wintermute.task_id", task.id)
            span.set_attribute("wintermute.work_unit_id", work_unit.id)
            span.set_attribute("wintermute.domain", work_unit.domain)
            if work_unit.target:
                span.set_attribute("wintermute.target", work_unit.target)
            span.set_attribute("wintermute.complexity", work_unit.complexity)
            if work_unit.skills:
                span.set_attribute("wintermute.skills", ",".join(work_unit.skills))
            try:
                result = await self._execute_work_unit_impl(
                    task,
                    work_unit,
                    model_override=model_override,
                    use_worktree=use_worktree,
                    event_callback=event_callback,
                    interaction_callback=interaction_callback,
                    attachments=attachments,
                )
                span.set_attribute("wintermute.pipeline", work_unit.pipeline_template)
                span.set_attribute("wintermute.work_unit.status", work_unit.status)
                wintermute_metrics.record_work_unit(
                    status=work_unit.status,
                    domain=work_unit.domain,
                    pipeline=work_unit.pipeline_template,
                )
                return result
            except asyncio.CancelledError:
                is_cancelled = task.status == TaskStatus.CANCELLED
                work_unit.status = (
                    WorkUnitStatus.CANCELLED.value
                    if is_cancelled
                    else WorkUnitStatus.PAUSED.value
                )
                work_unit.pause_reason = "" if is_cancelled else "operator"
                await self.storage.patch_work_unit(
                    work_unit.id,
                    status=work_unit.status,
                    pause_reason=work_unit.pause_reason,
                )
                ev_type = (
                    "WORK_UNIT_CANCELLED"
                    if is_cancelled
                    else "WORK_UNIT_PAUSED"
                )
                try:
                    await asyncio.shield(
                        self._emit(
                            task.id,
                            ev_type,
                            f"[{work_unit.id}] {work_unit.status.title()}",
                            {
                                "work_unit_id": work_unit.id,
                                "domain": work_unit.domain,
                                "target": work_unit.target,
                                "status": work_unit.status,
                                "pause_reason": work_unit.pause_reason,
                                "title": work_unit.title,
                            },
                            event_callback=event_callback,
                        )
                    )
                except (asyncio.CancelledError, Exception):
                    pass
                raise
            except Exception as exc:
                record_span_exception(span, exc)
                work_unit.status = WorkUnitStatus.FAILED.value
                work_unit.summary = str(exc)[:1000]
                await self.storage.patch_work_unit(
                    work_unit.id,
                    status=WorkUnitStatus.FAILED,
                    summary=work_unit.summary,
                )
                wintermute_metrics.record_work_unit(
                    status="FAILED",
                    domain=work_unit.domain,
                    pipeline=work_unit.pipeline_template,
                )
                await self._emit(
                    task.id,
                    "WORK_UNIT_FAILED",
                    f"[{work_unit.id}] Failed: {exc}",
                    {"work_unit_id": work_unit.id, "error": str(exc)},
                    event_callback=event_callback,
                )
                raise

    async def _execute_work_unit_impl(
        self,
        task: Task,
        work_unit: WorkUnit,
        *,
        model_override: str | None = None,
        use_worktree: bool | None = None,
        event_callback: EventCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> PipelineRunResult:
        template = self.resolve_template(work_unit)
        tracer = get_tracer()
        work_unit.pipeline_template = template.name
        work_unit.status = WorkUnitStatus.RUNNING.value
        work_unit.pause_reason = ""
        wt_kwargs: dict[str, Any] = {}
        if use_worktree is False:
            wt_kwargs["use_worktree"] = False
        wt_info = await self.worktree.ensure_worktree(task.id, **wt_kwargs)
        if not task.worktree_path:
            task.worktree_path = wt_info.root_path
            task.branch_name = wt_info.branch_name
            await self.storage.patch_task(
                task.id,
                worktree_path=wt_info.root_path,
                branch_name=wt_info.branch_name,
            )

        current_stage_ref: dict[str, str] = {"name": ""}

        async def _pre_write_materialize(raw_path: str) -> str | None:
            wt_abs = Path(os.path.abspath(wt_info.root_path))
            ws_abs = Path(os.path.abspath(self.config.workspace.workspace_root))
            raw_p = Path(raw_path)
            cand = Path(os.path.abspath(raw_p if raw_p.is_absolute() else wt_abs / raw_p))
            matched_repo: str | None = None
            repo_rel_str: str = raw_path
            for base in (wt_abs, ws_abs):
                try:
                    rel = cand.relative_to(base)
                    if rel.parts and rel.parts[0] in self.config.workspace.sub_repos:
                        matched_repo = rel.parts[0]
                        repo_rel_str = str(Path(*rel.parts[1:])) if len(rel.parts) > 1 else ""
                        break
                    repo_rel_str = str(rel)
                except ValueError:
                    continue
            if current_stage_ref["name"] == "write_tests" and repo_rel_str and not _is_test_file_path(repo_rel_str):
                return (
                    f"Stage 'write_tests' only allows creating or editing test files "
                    f"(e.g. under `tests/` or `*_test.*`); '{repo_rel_str}' is a production file. "
                    f"Save production changes for the next `implement` stage."
                )
            if matched_repo:
                await self.worktree.ensure_materialized(task.id, [matched_repo])
            elif work_unit.domain in self.config.workspace.sub_repos:
                await self.worktree.ensure_materialized(task.id, [work_unit.domain])
            return None

        stage_history: list[str] = []
        last_failure_output = ""
        last_review_feedback = ""
        last_recovered_failure = ""
        last_fix_summary = ""
        initial_fp = await self._get_scoped_fingerprint(task.id, work_unit)
        idx = self._compute_resume_stage_idx(template, work_unit, initial_fp)
        forced_jump_idx: int | None = None
        rewound_for_commit: set[str] = set()
        max_steps = max(25, len(template.stages) * (template.max_retries_per_gate + 3))
        steps = 0

        while idx < len(template.stages):
            steps += 1
            if steps > max_steps:
                return await self._escalate(
                    task,
                    work_unit,
                    stage_history,
                    f"Pipeline exceeded maximum stage transitions ({max_steps}).",
                    event_callback=event_callback,
                )

            stage = template.stages[idx]
            if stage.run_only_on_failure and forced_jump_idx != idx:
                idx += 1
                continue
            forced_jump_idx = None

            work_unit.current_stage_idx = idx
            work_unit.current_stage_name = stage.name
            current_stage_ref["name"] = stage.name
            await self.storage.upsert_work_unit(work_unit)
            stage_history.append(stage.name)

            await self._emit(
                task.id,
                "STAGE_STARTED",
                f"[{work_unit.id}] Entering stage '{stage.name}' ({stage.kind.value})",
                {
                    "work_unit_id": work_unit.id,
                    "stage": stage.name,
                    "kind": stage.kind.value,
                    "role": stage.role or "",
                    "pipeline": template.name,
                },
                event_callback=event_callback,
            )

            if stage.kind == StageKind.AGENT:
                verdict = await self.cost_controller.check_budget(task)
                if not verdict.allowed:
                    work_unit.status = WorkUnitStatus.PAUSED.value
                    work_unit.pause_reason = "budget"
                    await self.storage.patch_work_unit(
                        work_unit.id,
                        status=WorkUnitStatus.PAUSED,
                        pause_reason="budget",
                    )
                    if self.config.cost.policy.pause_on_budget_exceeded:
                        # Notify Session layer via typed outcome; Session state machine
                        # updates TaskStatus.PAUSED_BUDGET via patch_task.
                        task.status = TaskStatus.PAUSED_BUDGET
                        task.updated_at = utcnow_iso()
                        await self.storage.patch_task(
                            task.id,
                            status=TaskStatus.PAUSED_BUDGET,
                            updated_at=task.updated_at,
                        )
                    return PipelineRunResult(
                        completed=False,
                        work_unit=work_unit,
                        escalated_to_tech_lead=False,
                        escalation_reason=verdict.reason,
                        stage_history=stage_history,
                        outcome=WorkUnitOutcomeKind.BUDGET_EXCEEDED,
                    )

                role = self.resolve_role(stage, work_unit)
                role_cfg = self.config.agents[role.value]
                model_profile = self.config.models[model_override or role_cfg.model]
                effective_read_only = stage.read_only or role_cfg.read_only
                if (
                    not effective_read_only
                    and work_unit.domain in self.config.workspace.sub_repos
                    and hasattr(self.worktree, "ensure_materialized")
                ):
                    await self.worktree.ensure_materialized(task.id, [work_unit.domain])

                escalation_state: dict[str, str] = {}

                async def _on_stage_escalate(
                    brief: str,
                    domain: str = "",
                    target: str = "",
                    *,
                    _esc_state: dict[str, str] = escalation_state,
                ) -> str:
                    _esc_state["brief"] = brief.strip()
                    _esc_state["domain"] = domain.strip()
                    _esc_state["target"] = target.strip()
                    return (
                        "Escalation recorded. Stop now and briefly summarize the "
                        "blocker or question for the Tech Lead."
                    )

                tools = list(
                    self.just_tools.get_tools_for(
                        role,
                        domain=work_unit.domain,
                        task_id=task.id,
                        escalate_callback=_on_stage_escalate,
                        event_callback=event_callback,
                    )
                )
                if self.knowledge is not None:
                    memory_tools = self.knowledge.build_memory_tools(
                        default_domain=work_unit.domain,
                        default_target=work_unit.target or work_unit.title,
                        read_only=effective_read_only,
                        agent=role.value,
                    )
                    tools.extend(
                        tool
                        for tool in memory_tools
                        if role_cfg.is_tool_allowed(
                            getattr(tool, "__name__", str(tool))
                        )
                    )

                prompt = await self._build_stage_prompt(
                    task=task,
                    work_unit=work_unit,
                    stage=stage,
                    last_failure_output=last_failure_output,
                    review_feedback=last_review_feedback,
                )
                if role_cfg.is_tool_allowed("escalate_to_orchestrator") or role_cfg.is_tool_allowed("escalate_to_tech_lead"):
                    if effective_read_only:
                        prompt = (
                            f"{prompt}\n\n"
                            "If you are blocked or need clarification from the Orchestrator, call "
                            "`escalate_to_orchestrator(brief=...)` instead of stopping with a question."
                        )
                    else:
                        prompt = (
                            f"{prompt}\n\n"
                            "If no file changes are needed (e.g. target is already up-to-date and passes verification), "
                            "or if you are blocked or need clarification from the Orchestrator, call "
                            "`escalate_to_orchestrator(brief=...)` instead of making dummy edits or stopping with a question."
                        )

                before_mtime = await self._get_latest_mtime(
                    task.id, domain=work_unit.domain, target=work_unit.target
                )
                require_fresh_edits = bool(last_review_feedback)
                pre_existing_dirty = (
                    await self._has_uncommitted_target_edits(task.id, work_unit)
                    if stage.require_file_edits and not require_fresh_edits
                    else False
                )

                async def _stop_gate(
                    response_text: str,
                    continuation_count: int,
                    *,
                    req_edits: bool = stage.require_file_edits,
                    stage_name: str = stage.name,
                    baseline_mtime: float = before_mtime,
                    has_prior_dirty: bool = pre_existing_dirty,
                    fresh_edits_only: bool = require_fresh_edits,
                    esc_state: dict[str, str] = escalation_state,
                ) -> tuple[bool, str]:
                    if not req_edits or esc_state:
                        return True, ""
                    if continuation_count >= 1:
                        return True, ""
                    current_mtime = await self._get_latest_mtime(
                        task.id, domain=work_unit.domain, target=work_unit.target
                    )
                    if current_mtime > baseline_mtime:
                        return True, ""
                    if not fresh_edits_only and (
                        has_prior_dirty
                        or await self._has_uncommitted_target_edits(task.id, work_unit)
                    ):
                        return True, ""
                    reason = (
                        f"Stage '{stage_name}' requires creating or editing files "
                        "in the worktree before stopping (or call `escalate_to_orchestrator` if no changes are needed or if blocked)."
                    )
                    await self._emit(
                        task.id,
                        "STAGE_STOP_GATE_REJECTED",
                        reason,
                        {"work_unit_id": work_unit.id, "stage": stage_name},
                        event_callback=event_callback,
                    )
                    return False, reason

                run_id = new_id("run")
                run_started_at = utcnow_iso()
                with telemetry_context(session_id=task.id, agent=role.value), tracer.start_as_current_span("wintermute.stage") as stage_span:
                    self._set_stage_span_attributes(
                        stage_span, task.id, work_unit, stage, role=role
                    )
                    stage_t0 = time.perf_counter()
                    wt_env = {
                        "STRAYLIGHT_PACKAGES_ROOT": str(Path(wt_info.root_path) / "packages"),
                        "STRAYLIGHT_BUILDER_ROOT": wt_info.build_root,
                        "STRAYLIGHT_BUILDER_OUTPUT_ROOT": str(
                            Path(wt_info.build_root) / "packages"
                        ),
                        "WINTERMUTE_TASK_ID": task.id,
                        "WINTERMUTE_WORK_UNIT_ID": work_unit.id,
                    }
                    use_review_schema = (
                        ReviewVerdict is not None
                        and stage.pass_git_diff
                        and role == AgentRole.REVIEWER
                    )

                    def _wu_event_callback(
                        ev_type: str, ev_payload: dict[str, Any]
                    ) -> None:
                        if event_callback is None:
                            return
                        enriched = dict(ev_payload) if ev_payload else {}
                        enriched.setdefault("work_unit_id", work_unit.id)
                        if work_unit.target:
                            enriched.setdefault("work_unit_target", work_unit.target)
                        event_callback(ev_type, enriched)

                    turn = await self.harness.run_stage_turn(
                        task=task,
                        work_unit=work_unit,
                        role=role,
                        prompt=prompt,
                        tools=tools,
                        worktree_path=wt_info.root_path,
                        read_only=effective_read_only,
                        stop_gate=_stop_gate if stage.require_file_edits else None,
                        model_override=model_override,
                        conversation_id=None,
                        pre_write_callback=(
                            None if effective_read_only else _pre_write_materialize
                        ),
                        interaction_callback=interaction_callback,
                        event_callback=_wu_event_callback if event_callback is not None else None,
                        exclude_skills=work_unit.skills or None,
                        env_overrides=wt_env,
                        response_schema=ReviewVerdict if use_review_schema else None,
                        attachments=attachments,
                    )
                    stage_ms = (time.perf_counter() - stage_t0) * 1000.0
                    stage_outcome = "escalated" if escalation_state else "ok"
                    wintermute_metrics.record_stage(
                        stage=stage.name,
                        kind=stage.kind.value,
                        domain=work_unit.domain,
                        outcome=stage_outcome,
                        duration_ms=stage_ms,
                    )

                after_mtime = await self._get_latest_mtime(
                    task.id, domain=work_unit.domain, target=work_unit.target
                )
                files_modified = (not effective_read_only and turn.files_modified) or (
                    after_mtime > before_mtime
                )
                if files_modified:
                    work_unit.last_file_modified_at = max(
                        work_unit.last_file_modified_at, after_mtime or time.time()
                    )
                if (
                    role != AgentRole.REVIEWER
                    or not stage.pass_git_diff
                ) and (
                    role != AgentRole.REVIEWER
                    or not _is_trivial_summary(turn.response_text)
                ):
                    work_unit.summary = turn.response_text[:1000]
                if (
                    role
                    in {
                        AgentRole.TROUBLESHOOTER,
                        AgentRole.SENIOR_CODER,
                        AgentRole.JUNIOR_CODER,
                        AgentRole.DOC_WRITER,
                    }
                    and files_modified
                    and not _is_trivial_summary(turn.response_text)
                ):
                    last_fix_summary = turn.response_text[:600]

                entry, post_verdict = await self.cost_controller.record_turn_usage(
                    task=task,
                    role=role,
                    model_profile=model_profile,
                    usage=turn.usage,
                    subagent_run_id=run_id,
                    service_tier=getattr(turn, "service_tier", None),
                )
                if event_callback is not None:
                    event_callback(
                        "COST_TICK",
                        {
                            "work_unit_id": work_unit.id,
                            "role": role.value,
                            "model_id": model_profile.model,
                            "usd_cost": entry.usd_cost,
                            "total_tokens": turn.usage.total_tokens,
                        },
                    )
                await self.storage.upsert_subagent_run(
                    SubagentRun(
                        id=run_id,
                        task_id=task.id,
                        work_unit_id=work_unit.id,
                        role=role,
                        model_alias=turn.model_alias or model_profile.alias,
                        model_id=turn.model_id or model_profile.model,
                        status="COMPLETED",
                        prompt=prompt[:500],
                        summary=turn.response_text[:500],
                        attempt=int(work_unit.attempt or 1),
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

                if not post_verdict.allowed:
                    work_unit.status = WorkUnitStatus.PAUSED.value
                    work_unit.pause_reason = "budget"
                    await self.storage.patch_work_unit(
                        work_unit.id,
                        status=WorkUnitStatus.PAUSED,
                        pause_reason="budget",
                    )
                    return PipelineRunResult(
                        completed=False,
                        work_unit=work_unit,
                        escalated_to_tech_lead=False,
                        escalation_reason=post_verdict.reason,
                        stage_history=stage_history,
                        outcome=WorkUnitOutcomeKind.BUDGET_EXCEEDED,
                    )

                normalized_stop = (turn.stop_reason or "UNSPECIFIED").removeprefix(
                    "StopReason."
                )
                turn_disp = getattr(turn, "disposition", None)
                disposition = (
                    turn_disp
                    if turn_disp is not None and turn_disp != TurnDisposition.COMPLETED
                    else classify_stop_reason(turn.stop_reason)
                )
                if disposition == TurnDisposition.INTERRUPTED:
                    is_cancelled = task.status == TaskStatus.CANCELLED
                    work_unit.status = (
                        WorkUnitStatus.CANCELLED.value
                        if is_cancelled
                        else WorkUnitStatus.PAUSED.value
                    )
                    work_unit.pause_reason = "" if is_cancelled else "operator"
                    await self.storage.patch_work_unit(
                        work_unit.id,
                        status=work_unit.status,
                        pause_reason=work_unit.pause_reason,
                    )
                    ev_type = (
                        "WORK_UNIT_CANCELLED" if is_cancelled else "WORK_UNIT_PAUSED"
                    )
                    await self._emit(
                        task.id,
                        ev_type,
                        f"[{work_unit.id}] Stage '{stage.name}' interrupted ({normalized_stop}).",
                        {
                            "work_unit_id": work_unit.id,
                            "stage": stage.name,
                            "stop_reason": normalized_stop,
                            "status": work_unit.status,
                            "pause_reason": work_unit.pause_reason,
                        },
                        event_callback=event_callback,
                    )
                    return PipelineRunResult(
                        completed=False,
                        work_unit=work_unit,
                        escalated_to_tech_lead=False,
                        stage_history=stage_history,
                        outcome=(
                            WorkUnitOutcomeKind.CANCELLED
                            if is_cancelled
                            else WorkUnitOutcomeKind.PAUSED
                        ),
                    )
                if disposition == TurnDisposition.RESOURCE_PAUSED:
                    work_unit.status = WorkUnitStatus.PAUSED.value
                    work_unit.pause_reason = "quota"
                    await self.storage.patch_work_unit(
                        work_unit.id,
                        status=work_unit.status,
                        pause_reason=work_unit.pause_reason,
                    )
                    await self._emit(
                        task.id,
                        "WORK_UNIT_PAUSED",
                        f"[{work_unit.id}] Stage '{stage.name}' paused due to resource/quota limit ({normalized_stop}).",
                        {
                            "work_unit_id": work_unit.id,
                            "stage": stage.name,
                            "stop_reason": normalized_stop,
                            "status": work_unit.status,
                            "pause_reason": work_unit.pause_reason,
                        },
                        event_callback=event_callback,
                    )
                    return PipelineRunResult(
                        completed=False,
                        work_unit=work_unit,
                        escalated_to_tech_lead=False,
                        escalation_reason=f"Stage '{stage.name}' paused due to resource/quota limit.",
                        stage_history=stage_history,
                        outcome=WorkUnitOutcomeKind.PAUSED,
                    )
                if disposition == TurnDisposition.LIMIT_EXCEEDED:
                    await self._emit(
                        task.id,
                        "STAGE_HALTED",
                        f"[{work_unit.id}] Stage '{stage.name}' halted early ({normalized_stop}).",
                        {
                            "work_unit_id": work_unit.id,
                            "stage": stage.name,
                            "stop_reason": normalized_stop,
                        },
                        event_callback=event_callback,
                    )
                    if escalation_state:
                        detail = escalation_state.get("brief") or (
                            f"Stage '{stage.name}' escalated before halting ({normalized_stop})."
                        )
                        return await self._escalate(
                            task,
                            work_unit,
                            stage_history,
                            detail,
                            event_callback=event_callback,
                        )
                    attempts = work_unit.gate_attempts.get(stage.name, 0) + 1
                    work_unit.gate_attempts[stage.name] = attempts
                    await self.storage.upsert_work_unit(work_unit)
                    if attempts >= template.max_retries_per_gate:
                        return await self._escalate(
                            task,
                            work_unit,
                            stage_history,
                            f"Stage '{stage.name}' halted with stop_reason={normalized_stop}.",
                            event_callback=event_callback,
                        )
                    last_failure_output = (
                        f"Stage '{stage.name}' halted early ({normalized_stop}); retrying."
                    )
                    if stage.run_only_on_failure:
                        forced_jump_idx = idx
                    continue

                if escalation_state:
                    has_dirty_now = (
                        files_modified
                        or pre_existing_dirty
                        or await self._has_uncommitted_target_edits(task.id, work_unit)
                    )
                    # If coder escalated purely because uncommitted edits are already present in
                    # the worktree (e.g. written in write_tests or a prior attempt) and the next
                    # stage is a deterministic validation gate, advance into validation -> commit
                    # instead of deadlocking in escalation.
                    brief_lower = (escalation_state.get("brief") or "").lower()
                    already_present_escalation = has_dirty_now and any(
                        phrase in brief_lower
                        for phrase in (
                            "no file changes",
                            "no additional file",
                            "no file edits",
                            "no edits needed",
                            "no changes needed",
                            "already present",
                            "already has",
                            "already updated",
                            "already implemented",
                        )
                    )
                    next_is_gate = (
                        idx + 1 < len(template.stages)
                        and template.stages[idx + 1].kind == StageKind.GATE
                    )
                    if already_present_escalation and next_is_gate:
                        work_unit.last_file_modified_at = max(
                            work_unit.last_file_modified_at, after_mtime or time.time()
                        )
                        await self._emit(
                            task.id,
                            "STAGE_ADVANCED_WITH_EXISTING_EDITS",
                            (
                                f"[{work_unit.id}] Stage '{stage.name}' found existing uncommitted edits "
                                "in worktree; proceeding to validation gate."
                            ),
                            {"work_unit_id": work_unit.id, "stage": stage.name},
                            event_callback=event_callback,
                        )
                        idx += 1
                        continue
                    detail = escalation_state.get("brief") or (
                        f"Stage '{stage.name}' escalated to Tech Lead."
                    )
                    return await self._escalate(
                        task,
                        work_unit,
                        stage_history,
                        detail,
                        event_callback=event_callback,
                    )

                if stage.require_file_edits and not files_modified:
                    if not require_fresh_edits and (
                        pre_existing_dirty
                        or await self._has_uncommitted_target_edits(task.id, work_unit)
                    ):
                        work_unit.last_file_modified_at = max(
                            work_unit.last_file_modified_at, after_mtime or time.time()
                        )
                        await self._emit(
                            task.id,
                            "STAGE_ADVANCED_WITH_EXISTING_EDITS",
                            (
                                f"[{work_unit.id}] Stage '{stage.name}' satisfied by existing "
                                "uncommitted worktree edits; advancing."
                            ),
                            {"work_unit_id": work_unit.id, "stage": stage.name},
                            event_callback=event_callback,
                        )
                    else:
                        attempts = work_unit.gate_attempts.get(stage.name, 0) + 1
                        work_unit.gate_attempts[stage.name] = attempts
                        await self.storage.upsert_work_unit(work_unit)
                        if attempts >= template.max_retries_per_gate:
                            return await self._escalate(
                                task,
                                work_unit,
                                stage_history,
                                f"Stage '{stage.name}' required file edits but none were made after {attempts} attempt(s).",
                                event_callback=event_callback,
                            )
                        last_failure_output = (
                            f"Stage '{stage.name}' completed without modifying any files."
                        )
                        continue

                verdict = _extract_review_verdict(turn.structured_output)
                review_rejected = verdict is not None and verdict[0] is False
                if review_rejected:
                    assert verdict is not None
                    feedback = _format_review_feedback(
                        verdict[1], verdict[2], turn.response_text
                    )
                    attempts = work_unit.gate_attempts.get(stage.name, 0) + 1
                    work_unit.gate_attempts[stage.name] = attempts
                    await self.storage.upsert_work_unit(work_unit)
                    await self._emit(
                        task.id,
                        "REVIEW_CHANGES_REQUESTED",
                        f"[{work_unit.id}] Reviewer requested changes (attempt {attempts}/{template.max_retries_per_gate}): {verdict[1] or 'See issues.'}",
                        {
                            "work_unit_id": work_unit.id,
                            "stage": stage.name,
                            "attempt": attempts,
                            "summary": verdict[1],
                            "issues": verdict[2],
                            "on_fail_goto": stage.on_fail_goto or "",
                        },
                        event_callback=event_callback,
                    )
                    if attempts >= template.max_retries_per_gate or not stage.on_fail_goto:
                        return await self._escalate(
                            task,
                            work_unit,
                            stage_history,
                            f"Review stage '{stage.name}' requested changes {attempts} time(s):\n{feedback}",
                            event_callback=event_callback,
                        )
                    last_review_feedback = feedback
                    target_idx = template.stage_index(stage.on_fail_goto)
                    forced_jump_idx = target_idx
                    idx = target_idx
                    continue

                if role == AgentRole.REVIEWER and stage.pass_git_diff:
                    last_review_feedback = ""
                    approved_summary = (
                        verdict[1] if verdict is not None and verdict[1] else turn.response_text[:300]
                    )
                    await self._emit(
                        task.id,
                        "REVIEW_APPROVED",
                        f"[{work_unit.id}] Reviewer approved changes.",
                        {
                            "work_unit_id": work_unit.id,
                            "stage": stage.name,
                            "summary": approved_summary,
                        },
                        event_callback=event_callback,
                    )
                else:
                    last_review_feedback = ""

                if (
                    stage.skip_next_gate_if_unmodified
                    and not files_modified
                    and not review_rejected
                ):
                    await self._emit(
                        task.id,
                        "STAGE_SKIPPED",
                        f"[{work_unit.id}] Reviewer made 0 edits; skipping subsequent gate.",
                        {"work_unit_id": work_unit.id, "stage": stage.name},
                        event_callback=event_callback,
                    )
                    if (
                        idx + 1 < len(template.stages)
                        and template.stages[idx + 1].kind == StageKind.GATE
                    ):
                        idx += 2
                        continue

                if stage.on_complete_goto:
                    target_idx = template.stage_index(stage.on_complete_goto)
                    forced_jump_idx = target_idx
                    idx = target_idx
                    continue

                idx += 1
                continue

            if stage.kind == StageKind.GATE:
                validators = self.resolve_validators(stage, work_unit)
                all_passed = True
                combined_outputs: list[str] = []
                before_dirty: dict[str, set[str]] | None = (
                    await self.worktree.snapshot_dirty_paths(task.id)
                    if hasattr(self.worktree, "snapshot_dirty_paths")
                    else None
                )
                try:
                    with tracer.start_as_current_span("wintermute.stage") as gate_span:
                        self._set_stage_span_attributes(gate_span, task.id, work_unit, stage)
                        gate_span.set_attribute("wintermute.validators", ",".join(validators))
                        gate_t0 = time.perf_counter()
                        for validator in validators:
                            ok, output = await self.just_tools.run_validator(
                                validator,
                                task_id=task.id,
                                domain=work_unit.domain,
                                target=work_unit.target,
                                work_unit_id=work_unit.id,
                            )
                            wintermute_metrics.record_gate(
                                stage=stage.name, validator=validator, passed=ok
                            )
                            combined_outputs.append(f"$ rig {validator}\n{output}".strip())
                            if not ok:
                                all_passed = False
                                break
                        gate_span.set_attribute("wintermute.gate.passed", all_passed)
                        wintermute_metrics.record_stage(
                            stage=stage.name,
                            kind=stage.kind.value,
                            domain=work_unit.domain,
                            outcome="passed" if all_passed else "failed",
                            duration_ms=(time.perf_counter() - gate_t0) * 1000.0,
                        )
                finally:
                    if before_dirty is not None and hasattr(self.worktree, "discard_paths"):
                        after_dirty = await self.worktree.snapshot_dirty_paths(task.id)
                        scope = scope_for_work_unit(work_unit)
                        for repo, paths in after_dirty.items():
                            new_paths = paths - before_dirty.get(repo, set())
                            out_of_scope = sorted(
                                p
                                for p in new_paths
                                if repo != scope.repo or not scope_matches_path(scope, p)
                            )
                            if out_of_scope:
                                cleaned = await self.worktree.discard_paths(
                                    task.id, repo, out_of_scope
                                )
                                if cleaned:
                                    await self._emit(
                                        task.id,
                                        "WORKTREE_SIDE_EFFECT_CLEANED",
                                        f"[{work_unit.id}] Cleaned {len(cleaned)} out-of-scope file(s) created by gate '{stage.name}' in '{repo}'.",
                                        {
                                            "work_unit_id": work_unit.id,
                                            "stage": stage.name,
                                            "repo": repo,
                                            "paths": cleaned,
                                        },
                                        event_callback=event_callback,
                                    )

                gate_report = "\n\n".join(combined_outputs)
                fp = await self._get_scoped_fingerprint(task.id, work_unit)
                if all_passed:
                    work_unit.gate_attestations[stage.name] = fp or f"ts:{time.time()}"
                    work_unit.last_gate_passed_at = time.time()
                    last_failure_output = ""
                    await self.storage.upsert_work_unit(work_unit)
                    await self._emit(
                        task.id,
                        "GATE_PASSED",
                        f"[{work_unit.id}] Gate '{stage.name}' passed ({', '.join(validators)})",
                        {
                            "work_unit_id": work_unit.id,
                            "stage": stage.name,
                            "validators": list(validators),
                        },
                        event_callback=event_callback,
                    )
                    idx += 1
                    continue

                work_unit.gate_attestations.pop(stage.name, None)
                attempts = work_unit.gate_attempts.get(stage.name, 0) + 1
                work_unit.gate_attempts[stage.name] = attempts
                last_failure_output = gate_report
                last_recovered_failure = (
                    _summarize_gate_failure(gate_report, max_chars=400)
                    or gate_report[:400]
                )
                await self.storage.upsert_work_unit(work_unit)
                await self._emit(
                    task.id,
                    "GATE_FAILED",
                    f"[{work_unit.id}] Gate '{stage.name}' failed (attempt {attempts}/{template.max_retries_per_gate})",
                    {
                        "work_unit_id": work_unit.id,
                        "stage": stage.name,
                        "attempt": attempts,
                        "validators": list(validators),
                        "error_summary": _summarize_gate_failure(gate_report),
                    },
                    event_callback=event_callback,
                )

                if attempts >= template.max_retries_per_gate:
                    return await self._escalate(
                        task,
                        work_unit,
                        stage_history,
                        f"Gate '{stage.name}' failed {attempts} time(s):\n{gate_report}",
                        event_callback=event_callback,
                    )

                if stage.on_fail_goto:
                    target_idx = template.stage_index(stage.on_fail_goto)
                    forced_jump_idx = target_idx
                    idx = target_idx
                continue

            if stage.kind == StageKind.COMMIT:
                with tracer.start_as_current_span("wintermute.stage") as commit_span:
                    self._set_stage_span_attributes(commit_span, task.id, work_unit, stage)
                    commit_t0 = time.perf_counter()
                    preceding_gates = [
                        (g_idx, g)
                        for g_idx, g in enumerate(template.stages[:idx])
                        if g.kind == StageKind.GATE
                    ]
                    fp = await self._get_scoped_fingerprint(task.id, work_unit)
                    unattested_gate: tuple[int, StageSpec] | None = None
                    if fp:
                        for g_idx, g in preceding_gates:
                            if work_unit.gate_attestations.get(g.name) != fp:
                                unattested_gate = (g_idx, g)
                                break
                    else:
                        if work_unit.last_file_modified_at > work_unit.last_gate_passed_at:
                            wintermute_metrics.record_stage(
                                stage=stage.name,
                                kind=stage.kind.value,
                                domain=work_unit.domain,
                                outcome="rejected",
                                duration_ms=(time.perf_counter() - commit_t0) * 1000.0,
                            )
                            return await self._escalate(
                                task,
                                work_unit,
                                stage_history,
                                (
                                    f"Refusing to commit '{work_unit.id}': files were modified after "
                                    "the last passing validation gate."
                                ),
                                event_callback=event_callback,
                            )
                        for g_idx, g in preceding_gates:
                            if g.name not in work_unit.gate_attestations:
                                unattested_gate = (g_idx, g)
                                break
                    if unattested_gate is not None:
                        g_idx, g = unattested_gate
                        if g.name not in rewound_for_commit:
                            rewound_for_commit.add(g.name)
                            await self._emit(
                                task.id,
                                "COMMIT_GATE_ATTESTATION_MISSING",
                                f"[{work_unit.id}] Gate '{g.name}' lacks a current attestation before commit; rewinding.",
                                {
                                    "work_unit_id": work_unit.id,
                                    "stage": stage.name,
                                    "gate": g.name,
                                    "fingerprint": fp,
                                },
                                event_callback=event_callback,
                            )
                            idx = g_idx
                            continue
                        wintermute_metrics.record_stage(
                            stage=stage.name,
                            kind=stage.kind.value,
                            domain=work_unit.domain,
                            outcome="rejected",
                            duration_ms=(time.perf_counter() - commit_t0) * 1000.0,
                        )
                        return await self._escalate(
                            task,
                            work_unit,
                            stage_history,
                            (
                                f"Refusing to commit '{work_unit.id}': gate '{g.name}' "
                                "remains unattested for current worktree state."
                            ),
                            event_callback=event_callback,
                        )
                    sub_repos = (
                        [work_unit.domain]
                        if work_unit.domain in self.config.workspace.sub_repos
                        else None
                    )
                    commit_msg = f"wintermute({work_unit.domain}): {work_unit.title}"
                    commit_sha = await self._commit_changes(
                        task.id,
                        commit_msg,
                        sub_repos=sub_repos,
                        target=work_unit.target,
                    )
                    work_unit.commit_sha = commit_sha
                    work_unit.status = WorkUnitStatus.COMPLETED.value
                    work_unit.pause_reason = ""
                    await self.storage.patch_work_unit(
                        work_unit.id,
                        commit_sha=commit_sha,
                        status=WorkUnitStatus.COMPLETED,
                        pause_reason="",
                    )
                    if commit_sha:
                        commit_span.set_attribute("worktree.commit_sha", commit_sha)
                    wintermute_metrics.record_stage(
                        stage=stage.name,
                        kind=stage.kind.value,
                        domain=work_unit.domain,
                        outcome="ok",
                        duration_ms=(time.perf_counter() - commit_t0) * 1000.0,
                    )
                    await self._emit(
                        task.id,
                        "WORK_UNIT_COMMITTED",
                        f"[{work_unit.id}] Committed changes ({commit_sha or 'no-op'})",
                        {"work_unit_id": work_unit.id, "commit_sha": commit_sha},
                        event_callback=event_callback,
                    )

                    if (
                        stage.capture_knowledge
                        and self.knowledge is not None
                        and last_recovered_failure
                    ):
                        resolution_text = (
                            last_fix_summary
                            or (
                                work_unit.summary[:600]
                                if not _is_trivial_summary(work_unit.summary)
                                else ""
                            )
                            or commit_msg
                        )
                        if not _is_trivial_summary(resolution_text):
                            await self.knowledge.record_note(
                                domain=work_unit.domain,
                                target=work_unit.target or work_unit.title,
                                issue=last_recovered_failure[:400],
                                resolution=resolution_text[:600],
                                outcome="success",
                                capture_type="automatic",
                            )

                    idx += 1
                    continue

        work_unit.status = WorkUnitStatus.COMPLETED.value
        work_unit.pause_reason = ""
        await self.storage.patch_work_unit(
            work_unit.id,
            status=WorkUnitStatus.COMPLETED,
            pause_reason="",
        )
        return PipelineRunResult(
            completed=True,
            work_unit=work_unit,
            escalated_to_tech_lead=False,
            stage_history=stage_history,
            outcome=WorkUnitOutcomeKind.COMPLETED,
        )

    async def _escalate(
        self,
        task: Task,
        work_unit: WorkUnit,
        stage_history: list[str],
        reason: str,
        *,
        event_callback: EventCallback | None = None,
    ) -> PipelineRunResult:
        work_unit.status = WorkUnitStatus.ESCALATED.value
        work_unit.pause_reason = ""
        work_unit.summary = (reason or work_unit.summary or "")[:1000]
        await self.storage.patch_work_unit(
            work_unit.id,
            status=WorkUnitStatus.ESCALATED,
            pause_reason="",
            summary=work_unit.summary,
        )
        await self._emit(
            task.id,
            "WORK_UNIT_ESCALATED",
            f"[{work_unit.id}] Escalated to orchestrator: {reason}",
            {"work_unit_id": work_unit.id, "reason": reason},
            event_callback=event_callback,
        )
        return PipelineRunResult(
            completed=False,
            work_unit=work_unit,
            escalated_to_tech_lead=True,
            escalation_reason=reason,
            stage_history=stage_history,
            outcome=WorkUnitOutcomeKind.ESCALATED,
        )

