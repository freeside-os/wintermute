"""Google Antigravity SDK harness adapter with policies, budgets, and stop gates."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from opentelemetry import trace

from app.application.ports import (
    AgentHarnessPort,
    BudgetScope,
    EventCallback,
    InteractionCallback,
    PreWriteCallback,
    StageTurnResult,
    StopGateCallback,
    is_transient_connection_error,
)
from app.bootstrap.config import AgentRoleConfig, ModelProfile, WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    telemetry_context,
    wintermute_metrics,
)
from app.domain.cost import TokenUsage
from app.domain.models import (
    AgentRole,
    Attachment,
    SubagentRun,
    Task,
    TaskStatus,
    TurnDisposition,
    WorkUnit,
    classify_stop_reason,
    new_id,
    utcnow_iso,
)

TurnRunner = Callable[[dict[str, Any]], Awaitable[StageTurnResult]]
_logger = logging.getLogger(__name__)
_TOOL_ERROR_MAX_LEN = 140


def _record_tool_outcome(
    *,
    call_id: Any,
    tool_name: str,
    err: Any,
    role: str,
    pending_calls: dict[str, tuple[str, str, float]],
    recorded_call_ids: set[str],
    event_callback: EventCallback | None = None,
    span: Any = None,
    loop_detector: Any = None,
    res_failed: bool = False,
) -> bool:
    """Record metrics, loop-detector state, span event, and event callback for one tool completion.

    Returns False if `call_id` was already recorded (caller should skip).
    """
    call_key = str(call_id) if call_id else ""
    if call_key and call_key in recorded_call_ids:
        return False
    if call_key:
        recorded_call_ids.add(call_key)
    if call_key and call_key in pending_calls:
        recorded_name, args_summary, started_at = pending_calls.pop(call_key)
        tool_name = recorded_name
        duration_ms: float | None = (time.perf_counter() - started_at) * 1000.0
    else:
        args_summary = ""
        duration_ms = None

    if loop_detector is not None:
        loop_detector.record_outcome(tool_name, failed=bool(err or res_failed))

    wintermute_metrics.record_tool_call(
        tool=tool_name,
        role=role,
        status="error" if err else "ok",
        duration_ms=duration_ms,
    )
    if err:
        compact_err = _compact_text(err if isinstance(err, str) else str(err), max_len=_TOOL_ERROR_MAX_LEN)
        cur_span = span if span is not None else trace.get_current_span()
        if cur_span.is_recording():
            cur_span.add_event(
                "tool.failed",
                {
                    "tool.name": tool_name,
                    "tool.args": args_summary,
                    "tool.error": compact_err,
                    "role": role,
                },
            )
        if event_callback is not None:
            event_callback(
                "TOOL_CALL_FAILED",
                {
                    "tool": tool_name,
                    "args": args_summary,
                    "error": compact_err,
                    "role": role,
                },
            )
    return True


def _usage_from_sdk_meta(usage_meta: Any) -> tuple[TokenUsage, str | None]:
    """Convert an SDK UsageMetadata object into (TokenUsage, service_tier)."""
    if usage_meta is None:
        return TokenUsage(), None
    prompt_tok = int(getattr(usage_meta, "prompt_token_count", 0) or 0)
    cached_tok = int(getattr(usage_meta, "cached_content_token_count", 0) or 0)
    cand_tok = int(getattr(usage_meta, "candidates_token_count", 0) or 0)
    thoughts_tok = int(getattr(usage_meta, "thoughts_token_count", 0) or 0)
    total_tok = int(getattr(usage_meta, "total_token_count", 0) or 0)
    if total_tok <= 0 and (prompt_tok or cand_tok or thoughts_tok):
        total_tok = prompt_tok + cand_tok + thoughts_tok
    raw_tier = getattr(usage_meta, "service_tier", None)
    tier_str: str | None = None
    if raw_tier is not None:
        val = getattr(raw_tier, "value", raw_tier)
        cleaned = str(val).strip().lower()
        if cleaned:
            tier_str = cleaned
    return (
        TokenUsage(
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            candidate_tokens=cand_tok,
            thoughts_tokens=thoughts_tok,
            total_tokens=total_tok,
        ),
        tier_str,
    )


def _subtract_usage(current: TokenUsage, baseline: TokenUsage) -> TokenUsage:
    """Return non-negative token delta (current - baseline)."""
    pt = max(0, current.prompt_tokens - baseline.prompt_tokens)
    ct = max(0, current.cached_tokens - baseline.cached_tokens)
    cdt = max(0, current.candidate_tokens - baseline.candidate_tokens)
    tt = max(0, current.thoughts_tokens - baseline.thoughts_tokens)
    tot = max(0, current.total_tokens - baseline.total_tokens)
    if tot <= 0 and (pt or cdt or tt):
        tot = pt + cdt + tt
    return TokenUsage(
        prompt_tokens=pt,
        cached_tokens=min(pt, ct),
        candidate_tokens=cdt,
        thoughts_tokens=tt,
        total_tokens=tot,
    )


RTK_SUPPORTED_EXES = frozenset(
    {"git", "rg", "grep", "find", "ls", "ruff", "docker", "kubectl", "gh"}
)
_RTK_SANDBOX_PREFIXES = ("/usr/local/bin/", "/usr/bin/", "/bin/")
_RTK_UNSAFE_SHELL_METACHARS = ("|", "&&", "||", ";", "\n", ">", "<", "$(", "`")
_RTK_LEADING_ENV_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)\s+)+"
)


@dataclass(slots=True)
class RtkRuntimeStats:
    """Process-local counters for RTK `run_command` hook evaluations."""

    rewritten_calls: int = 0
    skipped_calls: int = 0
    missing_calls: int = 0
    disabled_calls: int = 0
    by_command: dict[str, int] = field(default_factory=dict)
    last_rewritten_at: str | None = None

    def record(self, outcome: str, command: str) -> None:
        if outcome == "rewritten":
            self.rewritten_calls += 1
            self.by_command[command] = self.by_command.get(command, 0) + 1
            self.last_rewritten_at = utcnow_iso()
        elif outcome == "missing":
            self.missing_calls += 1
        elif outcome == "disabled":
            self.disabled_calls += 1
        else:
            self.skipped_calls += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "rewritten_calls": self.rewritten_calls,
            "skipped_calls": self.skipped_calls,
            "missing_calls": self.missing_calls,
            "disabled_calls": self.disabled_calls,
            "by_command": dict(sorted(self.by_command.items(), key=lambda kv: (-kv[1], kv[0]))),
            "last_rewritten_at": self.last_rewritten_at,
        }


def inspect_rtk_status(
    *,
    use_rtk: bool,
    stats: RtkRuntimeStats | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Inspect whether `rtk` is enabled, installed on PATH, and accessible inside the sandbox."""
    binary_path = which_fn("rtk")
    found = bool(binary_path)
    sandbox_accessible = False
    if binary_path:
        resolved = os.path.realpath(binary_path)
        sandbox_accessible = any(resolved.startswith(p) for p in _RTK_SANDBOX_PREFIXES)
    active = bool(use_rtk and found)
    if not use_rtk:
        status = "disabled"
    elif found:
        status = "active"
    else:
        status = "missing"
    counts = stats.to_dict() if stats is not None else RtkRuntimeStats().to_dict()
    return {
        "enabled": bool(use_rtk),
        "found": found,
        "active": active,
        "status": status,
        "binary_path": binary_path or "",
        "sandbox_accessible": sandbox_accessible,
        "supported_commands": sorted(RTK_SUPPORTED_EXES),
        **counts,
    }


def extract_rtk_command_exe(args: dict[str, Any] | None) -> str:
    """Return the normalized executable name for a `run_command` args dict, or '' if unavailable."""
    if not args or not isinstance(args, dict):
        return ""
    cmd_key = "CommandLine" if "CommandLine" in args else ("command" if "command" in args else "")
    if not cmd_key:
        return ""
    raw_cmd = str(args.get(cmd_key) or "").strip()
    if not raw_cmd:
        return ""
    try:
        tokens = shlex.split(raw_cmd)
    except ValueError:
        return ""
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return ""
    return os.path.basename(tokens[idx]).lower()


def maybe_wrap_command_with_rtk(
    args: dict[str, Any] | None,
    *,
    rtk_bin: str | None = None,
) -> dict[str, Any] | None:
    """Return modified_args wrapping simple dev CLI commands with `rtk` when available."""
    if not rtk_bin or not args or not isinstance(args, dict):
        return None
    cmd_key = "CommandLine" if "CommandLine" in args else ("command" if "command" in args else "")
    if not cmd_key:
        return None
    raw_cmd = str(args.get(cmd_key) or "").strip()
    if not raw_cmd or any(meta in raw_cmd for meta in _RTK_UNSAFE_SHELL_METACHARS):
        return None
    try:
        tokens = shlex.split(raw_cmd)
    except ValueError:
        return None
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None
    exe = os.path.basename(tokens[idx]).lower()
    if exe == "rtk" or exe not in RTK_SUPPORTED_EXES:
        return None
    rtk_tok = shlex.quote(rtk_bin)
    if idx > 0:
        env_match = _RTK_LEADING_ENV_RE.match(raw_cmd)
        if env_match is not None:
            prefix = env_match.group(0).rstrip()
            rest = raw_cmd[env_match.end() :]
            rewritten = f"{prefix} {rtk_tok} {rest}"
        else:
            prefix = " ".join(shlex.quote(t) for t in tokens[:idx])
            rest = " ".join(shlex.quote(t) for t in tokens[idx:])
            rewritten = f"{prefix} {rtk_tok} {rest}"
    else:
        rewritten = f"{rtk_tok} {raw_cmd}"
    return {cmd_key: rewritten}


def _record_turn_telemetry(
    span: Any,
    *,
    usage: TokenUsage,
    stop_reason: str,
    role: str,
    model_id: str,
    duration_ms: float,
) -> None:
    span.set_attribute("gen_ai.usage.input_tokens", usage.prompt_tokens)
    span.set_attribute("gen_ai.usage.cached_tokens", usage.cached_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", usage.candidate_tokens)
    span.set_attribute("gen_ai.usage.thoughts_tokens", usage.thoughts_tokens)
    span.set_attribute("gen_ai.usage.total_tokens", usage.total_tokens)
    span.set_attribute("wintermute.turn.stop_reason", stop_reason)
    wintermute_metrics.record_agent_turn(
        role=role,
        model_id=model_id,
        stop_reason=stop_reason,
        duration_ms=duration_ms,
    )


def build_attachment_prompt_and_media(
    prompt: str,
    attachments: Sequence[Attachment],
    app_data_dir: Path,
    *,
    types_mod: Any | None = None,
) -> tuple[str, list[Any]]:
    """Build annotated prompt text and optional SDK native Image items for attached screenshots.

    For MIME types natively supported by `google.antigravity.types.Image` (PNG, JPEG, WebP),
    constructs native `types.Image` content items AND appends a concise path reference so
    subagents and downstream stages can also inspect them. For unsupported native MIME types
    (e.g., GIF) or when the SDK module is unavailable, appends a `view_file` hint pointing to
    the absolute path under `app_data_dir`.
    """
    if not attachments:
        return prompt, []

    supported_mimes: frozenset[str] = (
        getattr(types_mod, "SUPPORTED_IMAGE_MIMES", frozenset())
        if types_mod is not None
        else frozenset()
    )
    image_cls = getattr(types_mod, "Image", None) if types_mod is not None else None

    annotations: list[str] = []
    media_items: list[Any] = []
    for att in attachments:
        abs_path = (app_data_dir / att.storage_relpath).resolve()
        attached_natively = False
        if (
            image_cls is not None
            and att.mime_type in supported_mimes
            and abs_path.is_file()
        ):
            try:
                media_items.append(
                    image_cls(
                        data=abs_path.read_bytes(),
                        mime_type=att.mime_type,
                        description=att.filename,
                    )
                )
                attached_natively = True
            except Exception as exc:
                _logger.warning(
                    "Failed to build native SDK Image for attachment %s (%s): %s",
                    att.id,
                    att.filename,
                    exc,
                )

        if attached_natively:
            annotations.append(
                f"[Attached screenshot: {att.filename} ({att.mime_type}, {att.size_bytes} bytes) at {abs_path}]"
            )
        else:
            annotations.append(
                f"[Attached screenshot: {att.filename} ({att.mime_type}, {att.size_bytes} bytes) at {abs_path} — use view_file to inspect this image]"
            )

    block = "\n".join(annotations)
    if prompt and prompt.strip():
        annotated_prompt = f"{prompt.rstrip()}\n\n{block}"
    else:
        annotated_prompt = block
    return annotated_prompt, media_items

_BLOCKED_RAW_COMMANDS = frozenset(
    {
        "cargo",
        "pytest",
        "straylight",
        "fstools",
        "bootstrap",
        "build-sandbox",
        "sandbox::build",
        "sandbox build",
        "docker build",
    }
)
_SHELL_WRAPPERS = frozenset({"env", "sudo", "nohup", "time", "command", "nice"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_CONVERSATION_ID_RE = re.compile(r"^[a-zA-Z0-9-]+$")
_WORKFLOW_ISOLATION_RE = re.compile(r"""workspace\s*=\s*["'](branch|share)["']""")
_LOOP_EXEMPT_TOOLS = frozenset({"get_work_unit_status", "list_directory"})


def validate_run_workflow_args(args: Any, *, worktree_path: str = "") -> str | None:
    """Reject `run_workflow` scripts that request SDK-managed worktree isolation."""
    if not isinstance(args, dict):
        return None
    script_src = args.get("Script") or args.get("script")
    if isinstance(script_src, str) and _WORKFLOW_ISOLATION_RE.search(script_src):
        return (
            "run_workflow must use workspace='inherit' in Wintermute; "
            "WorktreeManager owns multi-repo session worktrees."
        )
    script_path = args.get("ScriptPath") or args.get("script_path")
    if isinstance(script_path, str) and script_path.strip():
        candidate = Path(script_path.strip())
        if not candidate.is_absolute() and worktree_path:
            candidate = Path(worktree_path) / candidate
        try:
            if candidate.is_file():
                content = candidate.read_text(encoding="utf-8", errors="replace")
                if _WORKFLOW_ISOLATION_RE.search(content):
                    return (
                        "run_workflow script must use workspace='inherit' in Wintermute; "
                        "WorktreeManager owns multi-repo session worktrees."
                    )
        except OSError:
            pass
    return None


def _build_otel_hooks(agent_name: str) -> list[Any]:
    """Return SDK OTel hooks with a PostStep cleanup guard for client-tool spans."""
    from google.antigravity import types  # type: ignore[import-not-found]
    from google.antigravity.hooks import hooks as hooks_base  # type: ignore[import-not-found]
    from google.antigravity.utils.otel import (  # type: ignore[import-not-found]
        OTelPostStepHook,
        get_otel_hooks,
    )

    class _ToolSpanCleanupPostStepHook(hooks_base._PostStepHook):  # pylint: disable=protected-access
        async def run(self, context: hooks_base.HookContext, data: types.Step) -> None:
            tool_span = context.get_state("active_tool_span")
            if tool_span:
                if tool_span.is_recording():
                    if getattr(data, "status", None) == types.StepStatus.ERROR:
                        err_msg = getattr(data, "error", None) or "Tool execution failed"
                        tool_span.set_status(trace.StatusCode.ERROR, str(err_msg))
                    tool_span.end()
                context.set_state("active_tool_span", None)

    sdk_hooks = get_otel_hooks(agent_name=agent_name)
    out: list[Any] = []
    inserted = False
    for h in sdk_hooks:
        if isinstance(h, OTelPostStepHook) and not inserted:
            out.append(_ToolSpanCleanupPostStepHook())
            inserted = True
        out.append(h)
    if not inserted:
        out.append(_ToolSpanCleanupPostStepHook())
    return out


class ToolLoopDetector:
    """Detect stuck agent tool-call loops without blocking legitimate multi-item fan-out."""

    def __init__(
        self,
        *,
        max_identical_calls: int = 3,
        max_consecutive_failures: int = 4,
        window_size: int = 16,
    ) -> None:
        self.max_identical_calls = max_identical_calls
        self.max_consecutive_failures = max_consecutive_failures
        self.window_size = window_size
        self._recent_sigs: list[tuple[str, str]] = []
        self._consecutive_failures: dict[str, int] = {}

    @staticmethod
    def _canonical_args(args: Any) -> str:
        if args is None:
            return ""
        try:
            return json.dumps(args, sort_keys=True, default=str)[:400]
        except Exception:
            return str(args)[:400]

    def check_before_call(self, tool_name: str, args: Any) -> str | None:
        """Return a rejection reason if calling *tool_name* with *args* is a loop, else None."""
        if not tool_name or tool_name in _LOOP_EXEMPT_TOOLS:
            return None
        fail_count = self._consecutive_failures.get(tool_name, 0)
        if fail_count >= self.max_consecutive_failures:
            return (
                f"Loop detected: '{tool_name}' failed {fail_count} times consecutively. "
                f"Change strategy, inspect the error, delegate, or escalate instead of retrying."
            )
        sig = (tool_name, self._canonical_args(args))
        seen = sum(1 for item in self._recent_sigs if item == sig)
        if seen >= self.max_identical_calls - 1:
            return (
                f"Loop detected: '{tool_name}' was called with identical arguments "
                f"{seen + 1} times. Try a different approach, delegate, or escalate."
            )
        self._recent_sigs.append(sig)
        if len(self._recent_sigs) > self.window_size:
            del self._recent_sigs[0]
        return None

    def record_outcome(self, tool_name: str, *, failed: bool) -> None:
        """Update consecutive failure count for *tool_name* after execution."""
        if not tool_name:
            return
        if failed:
            self._consecutive_failures[tool_name] = (
                self._consecutive_failures.get(tool_name, 0) + 1
            )
        else:
            self._consecutive_failures.pop(tool_name, None)


def build_question_hook_result(
    spec_questions: Sequence[Any],
    answers: Sequence[str],
    types_mod: Any,
) -> Any:
    """Convert raw answer strings into structured SDK QuestionResponse entries."""
    if not answers:
        return types_mod.QuestionHookResult(responses=[], cancelled=True)
    if not spec_questions:
        return types_mod.QuestionHookResult(
            responses=[
                types_mod.QuestionResponse(freeform_response=str(ans))
                for ans in answers
            ],
            cancelled=False,
        )

    responses: list[Any] = []
    for idx, q in enumerate(spec_questions):
        if idx >= len(answers):
            responses.append(types_mod.QuestionResponse(skipped=True))
            continue
        ans_str = str(answers[idx]).strip()
        if not ans_str:
            responses.append(types_mod.QuestionResponse(skipped=True))
            continue

        options = getattr(q, "options", None) or []
        is_multi = bool(getattr(q, "is_multi_select", False))
        if options:
            by_id = {
                str(getattr(o, "id", "")).strip().lower(): str(getattr(o, "id", ""))
                for o in options
                if getattr(o, "id", "")
            }
            by_text = {
                str(getattr(o, "text", "")).strip().lower(): str(getattr(o, "id", ""))
                for o in options
                if getattr(o, "text", "") and getattr(o, "id", "")
            }
            tokens = (
                [t.strip() for t in re.split(r"[,;]+", ans_str) if t.strip()]
                if is_multi
                else [ans_str]
            )
            matched_ids: list[str] = []
            for tok in tokens:
                opt_id = by_id.get(tok.lower()) or by_text.get(tok.lower())
                if opt_id and opt_id not in matched_ids:
                    matched_ids.append(opt_id)
                elif not opt_id:
                    matched_ids = []
                    break
            if matched_ids:
                responses.append(
                    types_mod.QuestionResponse(selected_option_ids=matched_ids)
                )
                continue

        responses.append(types_mod.QuestionResponse(freeform_response=ans_str))

    return types_mod.QuestionHookResult(responses=responses, cancelled=False)


def _resolve_enabled_builtin_tools(
    role_cfg: AgentRoleConfig,
    *,
    effective_read_only: bool,
    has_subagents: bool,
    researcher_gated_run_cmd: bool,
    types_mod: Any,
) -> list[Any]:
    """Resolve sorted BuiltinTools for a root agent or subagent role."""
    explicit_only_builtins = {
        types_mod.BuiltinTools.GENERATE_IMAGE,
        types_mod.BuiltinTools.SCHEDULE,
        types_mod.BuiltinTools.RUN_WORKFLOW,
    }
    write_exec_builtins = {
        types_mod.BuiltinTools.EDIT_FILE,
        types_mod.BuiltinTools.CREATE_FILE,
        types_mod.BuiltinTools.RUN_COMMAND,
    }
    enabled: list[Any] = []
    for bt in types_mod.BuiltinTools:
        if bt == types_mod.BuiltinTools.FINISH:
            enabled.append(bt)
        elif bt == types_mod.BuiltinTools.INVOKE_SUBAGENT:
            if has_subagents:
                enabled.append(bt)
        elif bt == types_mod.BuiltinTools.RUN_COMMAND and researcher_gated_run_cmd:
            enabled.append(bt)
        elif bt in explicit_only_builtins:
            if role_cfg.allowed_tools and role_cfg.is_tool_allowed(bt.value):
                enabled.append(bt)
        elif bt in write_exec_builtins:
            if not effective_read_only and role_cfg.is_tool_allowed(bt.value):
                enabled.append(bt)
        elif role_cfg.is_tool_allowed(bt.value):
            enabled.append(bt)
    enabled.sort(key=lambda bt: bt.value)
    return enabled


def _build_templated_system_instructions(
    instructions: str | None,
    description: str,
    types_mod: Any,
) -> Any:
    """Wrap role markdown body in TemplatedSystemInstructions when non-empty."""
    if not instructions:
        return None
    return types_mod.TemplatedSystemInstructions(
        identity=description or None,
        sections=[
            types_mod.SystemInstructionSection(
                title="role_guidelines",
                content=instructions,
            )
        ],
    )


def _build_model_target(
    model_profile: ModelProfile,
    *,
    effective_thinking_level: str | None,
    is_vertex: bool,
    api_key: str | None,
    types_mod: Any,
) -> Any:
    """Construct a ModelTarget with GeminiModelOptions upfront (no post-init mutation)."""
    thinking_enum = None
    if effective_thinking_level:
        try:
            thinking_enum = types_mod.ThinkingLevel(
                effective_thinking_level.strip().lower()
            )
        except ValueError:
            thinking_enum = None

    tier_enum = None
    if model_profile.service_tier:
        try:
            tier_enum = types_mod.ServiceTier(
                model_profile.service_tier.strip().lower()
            )
        except ValueError:
            tier_enum = None

    options = None
    if (
        thinking_enum is not None
        or tier_enum is not None
        or model_profile.max_output_tokens is not None
    ):
        opt_kwargs: dict[str, Any] = {}
        if thinking_enum is not None:
            opt_kwargs["thinking_level"] = thinking_enum
        if tier_enum is not None:
            opt_kwargs["service_tier"] = tier_enum
        if model_profile.max_output_tokens is not None and model_profile.max_output_tokens > 0:
            opt_kwargs["max_output_tokens"] = model_profile.max_output_tokens
        options = types_mod.GeminiModelOptions(**opt_kwargs)

    if is_vertex:
        endpoint = types_mod.VertexEndpoint(
            project=model_profile.project,
            location=model_profile.location,
            api_key=api_key,
            options=options,
        )
    else:
        endpoint = types_mod.GeminiAPIEndpoint(
            api_key=api_key,
            options=options,
        )
    return types_mod.ModelTarget(
        name=model_profile.model,
        types=[types_mod.ModelType.TEXT],
        endpoint=endpoint,
    )


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on `&&`, `||`, `;`, `|`, and newlines while respecting quotes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(cmd[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            i += 1
            buf.append(cmd[i])
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in {";", "\n"}:
            segments.append("".join(buf))
            buf.clear()
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
            segments.append("".join(buf))
            buf.clear()
            i += 2
            continue
        if ch == "|":
            segments.append("".join(buf))
            buf.clear()
            i += 2 if i + 1 < n and cmd[i + 1] == "|" else 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        segments.append("".join(buf))
    return segments


def should_block_raw_command(args: dict[str, Any]) -> bool:
    """Policy predicate blocking raw cargo/pytest/straylight/fstools and bootstrap/sandbox build shell calls."""
    cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
    if not cmd:
        return False
    try:
        segments = _split_shell_segments(cmd)
    except Exception:
        segments = [cmd]
    for segment in segments:
        seg = segment.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        while tokens:
            head = tokens[0]
            if _ENV_ASSIGN_RE.match(head):
                tokens.pop(0)
                continue
            if os.path.basename(head).lower() in _SHELL_WRAPPERS:
                tokens.pop(0)
                continue
            break
        if not tokens:
            continue
        exe = os.path.basename(tokens[0]).lower()
        if exe in _BLOCKED_RAW_COMMANDS:
            return True
        if len(tokens) >= 2 and f"{exe} {tokens[1].lower()}" in _BLOCKED_RAW_COMMANDS:
            return True
    return False


_PATH_ARG_KEYS = (
    "path",
    "file_path",
    "TargetFile",
    "AbsolutePath",
    "DirectoryPath",
    "directory",
)
_QUERY_ARG_KEYS = ("query", "Query", "pattern", "Pattern")
_SCOPE_ARG_KEYS = ("SearchPath", "SearchDirectory", "path", "directory")
_CMD_ARG_KEYS = ("CommandLine", "command")

_FILE_TOOLS = frozenset({"view_file", "edit_file", "create_file", "write_to_file"})
_LIST_TOOLS = frozenset({"list_directory", "list_dir"})
_SEARCH_TOOLS = frozenset({"find_file", "find_by_name", "search_directory", "grep_search"})
_CMD_TOOLS = frozenset({"run_command"})


def _compact_text(value: Any, max_len: int = 88) -> str:
    """Collapse internal whitespace and truncate cleanly at word boundaries."""
    collapsed = " ".join(str(value).split())
    if len(collapsed) <= max_len:
        return collapsed
    clipped = collapsed[: max_len - 1].rstrip()
    if " " in clipped and len(clipped) > max_len // 2:
        clipped = clipped.rsplit(" ", 1)[0]
    return f"{clipped}…"


def _shorten_path(raw: Any, worktree_path: str | None) -> str:
    """Strip the active worktree prefix from paths when present."""
    text = str(raw).strip()
    if not text or not worktree_path:
        return text
    wt = worktree_path.rstrip("/")
    if text == wt:
        return "."
    prefix = f"{wt}/"
    if text.startswith(prefix):
        return text[len(prefix) :]
    return text


def _first_present(args: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        val = args.get(key)
        if val not in (None, ""):
            return val
    return None


def format_tool_args(
    tool_name: str,
    args: dict[str, Any] | None,
    *,
    worktree_path: str | None = None,
    max_len: int = 92,
) -> str:
    """Format tool parameters into a concise single-line preview for CLI telemetry."""
    if not args or not isinstance(args, dict):
        return ""

    if tool_name in _CMD_TOOLS:
        cmd = _first_present(args, _CMD_ARG_KEYS)
        if cmd is not None:
            return _compact_text(cmd, max_len=max_len)

    if tool_name in _FILE_TOOLS:
        raw_path = _first_present(args, _PATH_ARG_KEYS)
        if raw_path is not None:
            short = _shorten_path(raw_path, worktree_path)
            start = args.get("StartLine") or args.get("start_line")
            end = args.get("EndLine") or args.get("end_line")
            if start is not None and end is not None:
                return _compact_text(f"{short}:{start}-{end}", max_len=max_len)
            if start is not None:
                return _compact_text(f"{short}:{start}+", max_len=max_len)
            return _compact_text(short, max_len=max_len)

    if tool_name in _LIST_TOOLS:
        raw_path = _first_present(args, _PATH_ARG_KEYS)
        if raw_path is not None:
            return _compact_text(_shorten_path(raw_path, worktree_path) or ".", max_len=max_len)

    if tool_name in _SEARCH_TOOLS:
        query = _first_present(args, _QUERY_ARG_KEYS)
        scope = _first_present(args, _SCOPE_ARG_KEYS)
        if query is not None:
            q_part = f'"{_compact_text(query, max_len=44)}"'
            if scope is not None:
                short_scope = _shorten_path(scope, worktree_path) or "."
                return _compact_text(f"{q_part} in {short_scope}", max_len=max_len)
            return _compact_text(q_part, max_len=max_len)

    parts: list[str] = []
    for key, val in args.items():
        if val in (None, "") or key in {"SafeToAutoRun", "WaitMsBeforeAsync"}:
            continue
        if isinstance(val, str):
            rendered = _shorten_path(val, worktree_path) if "/" in val else val
            parts.append(f"{key}={_compact_text(rendered, max_len=38)}")
        elif isinstance(val, (int, float, bool)):
            parts.append(f"{key}={val}")
        elif isinstance(val, list):
            parts.append(f"{key}=[{len(val)} items]")
    return _compact_text(", ".join(parts), max_len=max_len)


def extract_intent_summary(raw_text: str, max_len: int = 140) -> str:
    """Extract a crisp one-line reasoning/intention headline without verbose dumps."""
    text = raw_text.strip()
    if not text:
        return ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Strip leading markdown heading markers and wrapping bold stars.
        line = re.sub(r"^[#>*\-\s]+", "", line).strip()
        if line.startswith("**") and line.endswith("**") and len(line) > 4:
            line = line[2:-2].strip()
        line = line.replace("**", "")
        if not line:
            continue
        sentence_end = re.search(r"[.!?](?:\s|$)", line)
        if sentence_end and sentence_end.start() >= 18:
            line = line[: sentence_end.end()].strip()
        return _compact_text(line, max_len=max_len)
    return ""


async def stream_chat_response(
    response: Any,
    *,
    event_callback: EventCallback | None,
    role: str,
    worktree_path: str | None = None,
    model_id: str = "",
    model_alias: str = "",
    work_unit_id: str | None = None,
    turn_id: str = "",
    pending_calls: dict[str, tuple[str, str, float]] | None = None,
    recorded_call_ids: set[str] | None = None,
) -> str:
    """Drain ChatResponse.chunks, collect assistant text, and emit concise telemetry."""
    from google.antigravity import types  # type: ignore[import-not-found]

    all_text_parts: list[str] = []
    thought_buf: list[str] = []
    step_text_buf: list[str] = []
    current_step_idx: int | None = None
    last_intent: str | None = None
    active_pending = pending_calls if pending_calls is not None else {}
    active_recorded = recorded_call_ids if recorded_call_ids is not None else set()
    stream_start = time.perf_counter()
    ttft_recorded = False
    last_emitted_tokens = 0
    active_span = trace.get_current_span()

    def _maybe_emit_live_usage() -> None:
        nonlocal last_emitted_tokens
        if event_callback is None:
            return
        usage_meta = getattr(response, "usage_metadata", None)
        if usage_meta is None:
            return
        total_tok = int(getattr(usage_meta, "total_token_count", 0) or 0)
        if total_tok <= last_emitted_tokens:
            return
        last_emitted_tokens = total_tok
        event_callback(
            "LIVE_USAGE_TICK",
            {
                "turn_id": turn_id,
                "work_unit_id": work_unit_id,
                "role": role,
                "model_alias": model_alias,
                "model_id": model_id,
                "prompt_tokens": int(getattr(usage_meta, "prompt_token_count", 0) or 0),
                "cached_tokens": int(getattr(usage_meta, "cached_content_token_count", 0) or 0),
                "candidate_tokens": int(getattr(usage_meta, "candidates_token_count", 0) or 0),
                "thoughts_tokens": int(getattr(usage_meta, "thoughts_token_count", 0) or 0),
                "total_tokens": total_tok,
            },
        )

    def _maybe_record_ttft() -> None:
        nonlocal ttft_recorded
        if ttft_recorded:
            return
        ttft_recorded = True
        ttft_ms = (time.perf_counter() - stream_start) * 1000.0
        if active_span.is_recording():
            active_span.set_attribute("wintermute.ttft_ms", round(ttft_ms, 2))
        if model_id:
            wintermute_metrics.record_ttft(role=role, model_id=model_id, ttft_ms=ttft_ms)

    def _reset_step(next_step: int) -> None:
        nonlocal current_step_idx
        if current_step_idx is not None and next_step != current_step_idx:
            thought_buf.clear()
            step_text_buf.clear()
            _maybe_emit_live_usage()
        current_step_idx = next_step

    def _emit_pre_tool_intent() -> None:
        nonlocal last_intent
        if event_callback is None:
            thought_buf.clear()
            step_text_buf.clear()
            return
        plan_text = "".join(step_text_buf).strip()
        thought_text = "".join(thought_buf).strip()
        thought_buf.clear()
        step_text_buf.clear()

        if plan_text:
            kind = "plan"
            summary = extract_intent_summary(plan_text)
        elif thought_text:
            kind = "thought"
            summary = extract_intent_summary(thought_text)
        else:
            return

        if summary and summary != last_intent:
            last_intent = summary
            event_callback(
                "AGENT_INTENT",
                {"role": role, "kind": kind, "summary": summary},
            )

    async for chunk in response.chunks:
        if isinstance(chunk, types.Thought):
            _maybe_record_ttft()
            _reset_step(chunk.step_index)
            thought_buf.append(chunk.text)
        elif isinstance(chunk, types.Text):
            _maybe_record_ttft()
            all_text_parts.append(chunk.text)
            _reset_step(chunk.step_index)
            step_text_buf.append(chunk.text)
        elif isinstance(chunk, types.ToolCall):
            _maybe_record_ttft()
            _emit_pre_tool_intent()
            tool_name = str(getattr(chunk, "name", "unknown"))
            raw_args = getattr(chunk, "args", None)
            args_summary = format_tool_args(
                tool_name,
                raw_args if isinstance(raw_args, dict) else None,
                worktree_path=worktree_path,
            )
            call_id = getattr(chunk, "id", None)
            if call_id:
                active_pending[str(call_id)] = (tool_name, args_summary, time.perf_counter())
            if event_callback is not None:
                tc_payload: dict[str, Any] = {
                    "tool": tool_name,
                    "args": args_summary,
                    "role": role,
                    "work_unit_id": work_unit_id,
                }
                if call_id:
                    tc_payload["call_id"] = str(call_id)
                event_callback("TOOL_CALL_STARTED", tc_payload)
            _maybe_emit_live_usage()
        elif isinstance(chunk, types.ToolResult):
            _record_tool_outcome(
                call_id=getattr(chunk, "id", None),
                tool_name=str(getattr(chunk, "name", "unknown")),
                err=getattr(chunk, "error", None),
                role=role,
                pending_calls=active_pending,
                recorded_call_ids=active_recorded,
                event_callback=event_callback,
                span=active_span,
            )
            _maybe_emit_live_usage()

    return "".join(all_text_parts)


@dataclass(slots=True)
class AntigravityHarnessAdapter(AgentHarnessPort):
    config: WintermuteConfig
    turn_runner: TurnRunner | None = None
    cost_controller: Any | None = None
    storage: Any | None = None
    _cancelled_tasks: set[str] = field(default_factory=set)
    _active_turns: dict[str, set[asyncio.Task[Any]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _active_responses: dict[str, set[Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _rtk_stats: RtkRuntimeStats = field(
        default_factory=RtkRuntimeStats, init=False, repr=False
    )

    def get_rtk_stats(self) -> RtkRuntimeStats:
        return self._rtk_stats

    async def _flush_aborted_turn_usage(
        self,
        *,
        task: Task,
        work_unit: WorkUnit | None,
        role: AgentRole,
        model_profile: ModelProfile,
        usage: TokenUsage,
        service_tier: str | None,
        prompt_preview: str,
        started_at: str,
        reason_label: str,
        event_callback: EventCallback | None,
    ) -> None:
        """Persist token spend consumed before an exception, disconnect, or cancellation."""
        if self.cost_controller is None or usage.total_tokens <= 0:
            return
        run_id = new_id("run")
        try:
            entry, _ = await self.cost_controller.record_turn_usage(
                task=task,
                role=role,
                model_profile=model_profile,
                usage=usage,
                subagent_run_id=run_id,
                service_tier=service_tier,
            )
            if event_callback is not None:
                event_callback(
                    "COST_TICK",
                    {
                        "work_unit_id": work_unit.id if work_unit else None,
                        "role": role.value,
                        "model_id": model_profile.model,
                        "usd_cost": entry.usd_cost,
                        "total_tokens": usage.total_tokens,
                        "partial": True,
                    },
                )
            if self.storage is not None:
                await self.storage.upsert_subagent_run(
                    SubagentRun(
                        id=run_id,
                        task_id=task.id,
                        work_unit_id=work_unit.id if work_unit else None,
                        role=role,
                        model_alias=model_profile.alias,
                        model_id=model_profile.model,
                        status="INTERRUPTED",
                        prompt=prompt_preview[:500],
                        summary=f"[Partial turn usage flushed on {reason_label}]",
                        attempt=int(work_unit.attempt or 1) if work_unit is not None else 1,
                        prompt_tokens=usage.prompt_tokens,
                        cached_tokens=usage.cached_tokens,
                        candidate_tokens=usage.candidate_tokens,
                        thoughts_tokens=usage.thoughts_tokens,
                        total_tokens=usage.total_tokens,
                        usd_cost=entry.usd_cost,
                        started_at=started_at,
                        completed_at=utcnow_iso(),
                    )
                )
        except Exception as flush_exc:
            _logger.warning(
                "Failed to flush partial turn usage for task=%s role=%s: %s",
                task.id,
                role.value,
                flush_exc,
            )

    def uncancel_task(self, task_id: str) -> None:
        self._cancelled_tasks.discard(task_id)

    def _resolve_skill_paths(self, skill_names: Sequence[str]) -> list[str]:
        return sorted(
            str(skill.path.parent)
            for s_name in skill_names
            if (skill := self.config.resolve_skill(s_name)) is not None
            and skill.path is not None
            and skill.path.parent.exists()
        )

    @staticmethod
    def _researcher_approval_policy(policy_mod: Any, tool_name: str, handler: Any) -> Any:
        return policy_mod.ask_user(
            tool_name,
            handler=handler,
            name="researcher_approve_run_command",
            reason="Researcher command execution always requires user approval.",
        )

    def build_sdk_agent_config(
        self,
        *,
        role: AgentRole,
        tools: Sequence[Callable[..., Any]],
        worktree_path: str,
        read_only: bool = False,
        stop_gate: StopGateCallback | None = None,
        budget_scope: BudgetScope = BudgetScope.LIFETIME,
        model_override: str | None = None,
        thinking_level_override: str | None = None,
        conversation_id: str | None = None,
        pre_write_callback: PreWriteCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
        subagent_tools: dict[str, Sequence[Callable[..., Any]]] | None = None,
        extra_skills: Sequence[str] | None = None,
        exclude_skills: Sequence[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        response_schema: type[Any] | dict[str, Any] | None = None,
        is_budget_paused: Callable[[], bool] | None = None,
        _pending_calls: dict[str, tuple[str, str, float]] | None = None,
        _recorded_call_ids: set[str] | None = None,
        _ephemeral_save_dir: str | None = None,
    ) -> Any:
        role_cfg: AgentRoleConfig = self.config.agents[role.value]
        effective_model_alias = model_override or role_cfg.model
        model_profile: ModelProfile = self.config.models[effective_model_alias]
        effective_thinking_level = (
            thinking_level_override
            or role_cfg.thinking_level
        )
        excluded_skills = {s.strip() for s in (exclude_skills or ()) if s.strip()}
        combined_skills: list[str] = []
        seen_skills: set[str] = set()
        for raw_skill in (*role_cfg.skills, *(extra_skills or ())):
            sname = raw_skill.strip()
            if sname and sname not in seen_skills and sname not in excluded_skills:
                seen_skills.add(sname)
                combined_skills.append(sname)
        skills_paths = self._resolve_skill_paths(combined_skills)
        system_instructions = self.config.resolve_agent_instructions(role.value)
        effective_read_only = read_only or role_cfg.read_only
        filtered_tools = sorted(
            (
                t
                for t in tools
                if role_cfg.is_tool_allowed(
                    getattr(t, "__name__", str(t)), include_macro_match=True
                )
            ),
            key=lambda t: getattr(t, "__name__", str(t)),
        )

        try:
            from google.antigravity import (  # type: ignore[import-not-found]
                LiteRTAgentConfig,
                LocalAgentConfig,
                LocalOpenAIAgentConfig,
                types,
            )
            from google.antigravity.hooks import hooks, policy  # type: ignore[import-not-found]
        except ImportError:
            # Structured descriptor when google-antigravity is absent in unit tests
            return {
                "provider": model_profile.provider,
                "model": model_profile.model,
                "thinking_level": effective_thinking_level,
                "compaction_token_threshold": role_cfg.compaction_token_threshold,
                "role": role.value,
                "system_instructions": system_instructions,
                "worktree_path": worktree_path,
                "read_only": effective_read_only,
                "skills_paths": skills_paths,
                "budget_scope": budget_scope.value,
                "conversation_id": conversation_id,
                "allowed_subagents": list(role_cfg.allowed_subagents),
                "allowed_tools": list(role_cfg.allowed_tools),
                "denied_tools": list(role_cfg.denied_tools),
                "tools": [getattr(t, "__name__", str(t)) for t in filtered_tools],
            }

        budget_kwargs: dict[str, Any] = {
            "max_model_calls": role_cfg.max_model_calls,
            "max_tool_calls": role_cfg.max_tool_calls,
            "max_total_tokens": role_cfg.max_total_tokens,
        }
        if role_cfg.max_input_tokens is not None and role_cfg.max_input_tokens > 0:
            budget_kwargs["max_input_tokens"] = role_cfg.max_input_tokens
        if role_cfg.max_output_tokens is not None and role_cfg.max_output_tokens > 0:
            budget_kwargs["max_output_tokens"] = role_cfg.max_output_tokens
        if hasattr(types, "BudgetScope"):
            budget_kwargs["scope"] = getattr(types.BudgetScope, budget_scope.value)
        budget_cfg = types.BudgetConfig(**budget_kwargs)

        subagent_configs: list[Any] = []
        subagent_allowed_names: set[str] = set()
        root_tool_names = {getattr(t, "__name__", str(t)) for t in filtered_tools}
        can_use_subagents = (
            bool(role_cfg.allowed_subagents)
            and not effective_read_only
            and not model_profile.lightweight
            and model_profile.provider != "litert"
            and role_cfg.is_tool_allowed("invoke_subagent")
        )
        if can_use_subagents:
            for sub_name in sorted(role_cfg.allowed_subagents):
                sub_role = self.config.agents.get(sub_name)
                if sub_role is None:
                    continue
                sub_model_alias = model_override or sub_role.model
                sub_model = self.config.models[sub_model_alias].model
                sub_read_only = sub_role.read_only
                sub_researcher_gated = (
                    sub_name == AgentRole.RESEARCHER.value
                    and sub_role.is_tool_allowed("run_command")
                )
                sub_builtins = _resolve_enabled_builtin_tools(
                    sub_role,
                    effective_read_only=sub_read_only,
                    has_subagents=False,
                    researcher_gated_run_cmd=sub_researcher_gated,
                    types_mod=types,
                )
                sub_caps = types.SubagentCapabilities(
                    enabled_tools=sub_builtins,
                    agent_behavior=types.AgentBehavior.AUTONOMOUS,
                    run_command_config=types.RunCommandConfig(enable_sandbox=True),
                )
                sub_skills_paths = self._resolve_skill_paths(sub_role.skills)
                sub_skills_cfg = (
                    types.SubagentOverrideSkillsConfig(skills_paths=sub_skills_paths)
                    if sub_skills_paths
                    else types.SubagentNoneSkillsConfig()
                )
                sub_tools_raw = (subagent_tools or {}).get(sub_name, ())
                sub_tools_list: list[Any] = []
                seen_sub_tools: set[str] = set()
                for st in sub_tools_raw:
                    tname = getattr(st, "__name__", str(st))
                    if tname in seen_sub_tools:
                        continue
                    if not sub_role.is_tool_allowed(tname, include_macro_match=True):
                        continue
                    seen_sub_tools.add(tname)
                    # Pass string name when already registered on root to avoid duplicate callable error.
                    sub_tools_list.append(tname if tname in root_tool_names else st)
                sub_sys_inst = _build_templated_system_instructions(
                    self.config.resolve_agent_instructions(sub_name),
                    sub_role.description,
                    types,
                )
                subagent_configs.append(
                    types.SubagentConfig(
                        name=sub_name,
                        description=sub_role.description or f"Freeside {sub_name} agent.",
                        system_instructions=sub_sys_inst,
                        model=sub_model,
                        capabilities=sub_caps,
                        tools=sub_tools_list,
                        skills_config=sub_skills_cfg,
                    )
                )
                subagent_allowed_names.update(bt.value for bt in sub_builtins)
                subagent_allowed_names.update(seen_sub_tools)

        researcher_gated_run_cmd = (
            role == AgentRole.RESEARCHER and role_cfg.is_tool_allowed("run_command")
        )
        enabled_builtin_tools = _resolve_enabled_builtin_tools(
            role_cfg,
            effective_read_only=effective_read_only,
            has_subagents=bool(subagent_configs),
            researcher_gated_run_cmd=researcher_gated_run_cmd,
            types_mod=types,
        )

        # SDK PolicyMatcher matches exact tool names or "*" (no fnmatch globs).
        # Build deny-first exact allowlist followed by deny_all().
        policies: list[Any] = []
        if not researcher_gated_run_cmd:

            def _raw_cmd_denied(args: dict[str, Any]) -> bool:
                blocked = should_block_raw_command(args)
                if blocked:
                    wintermute_metrics.record_policy_denial(
                        tool="run_command",
                        policy_name="block_raw_build_commands",
                        role=role.value,
                    )
                    cur_span = trace.get_current_span()
                    if cur_span.is_recording():
                        cur_span.add_event(
                            "policy.denied",
                            {
                                "tool": "run_command",
                                "policy": "block_raw_build_commands",
                                "role": role.value,
                            },
                        )
                return blocked

            policies.append(
                policy.deny(
                    "run_command",
                    when=_raw_cmd_denied,
                    reason="Raw cargo/pytest/straylight/fstools shell commands are blocked; use synthesized rig_* tools.",
                    name="block_raw_build_commands",
                )
            )
        denied_names: set[str] = set()
        if effective_read_only:
            ro_tools = (
                ("edit_file", "create_file")
                if researcher_gated_run_cmd
                else ("edit_file", "create_file", "run_command")
            )
            for ro_denied in ro_tools:
                policies.append(
                    policy.deny(
                        ro_denied,
                        reason=f"Role '{role.value}' is read-only in this stage.",
                    )
                )
                denied_names.add(ro_denied)

        for pat in role_cfg.denied_tools:
            if (
                not pat.startswith("@")
                and not any(ch in pat for ch in "*?[")
                and pat not in denied_names
                and pat not in subagent_allowed_names
            ):
                policies.append(policy.deny(pat, reason=f"Denied for role '{role.value}'."))
                denied_names.add(pat)

        for t in tools:
            tname = getattr(t, "__name__", str(t))
            if (
                role_cfg.is_tool_denied(tname)
                and tname not in denied_names
                and tname not in subagent_allowed_names
            ):
                policies.append(policy.deny(tname, reason=f"Denied for role '{role.value}'."))
                denied_names.add(tname)

        async def _approve_researcher_run_command(
            call: types.ToolCall, _reason: str | None = None
        ) -> bool:
            if interaction_callback is None:
                return False
            cmd_val = _first_present(call.args or {}, _CMD_ARG_KEYS)
            cmd_preview = str(cmd_val) if cmd_val is not None else str(call.args or "")
            answers = await interaction_callback(
                [
                    {
                        "question": (
                            f"Researcher wants to run command:\n  {cmd_preview}\n"
                            "Approve execution?"
                        ),
                        "options": [
                            {"id": "yes", "text": "Yes"},
                            {"id": "no", "text": "No"},
                        ],
                    }
                ]
            )
            if not answers:
                return False
            return str(answers[0]).strip().lower() in {
                "y",
                "yes",
                "approve",
                "approved",
                "true",
                "1",
            }

        allowed_names: set[str] = set()
        for t in filtered_tools:
            tname = getattr(t, "__name__", str(t))
            if tname not in denied_names and tname not in allowed_names:
                policies.append(policy.allow(tname))
                allowed_names.add(tname)
        for bt in enabled_builtin_tools:
            bname = bt.value
            if bname not in denied_names and bname not in allowed_names:
                if researcher_gated_run_cmd and bt == types.BuiltinTools.RUN_COMMAND:
                    policies.append(
                        self._researcher_approval_policy(
                            policy, bname, _approve_researcher_run_command
                        )
                    )
                else:
                    policies.append(policy.allow(bname))
                allowed_names.add(bname)
        subagent_gated_run_cmd = (
            any(s.name == AgentRole.RESEARCHER.value for s in subagent_configs)
            and "run_command" in subagent_allowed_names
        )
        for sub_allowed in sorted(subagent_allowed_names):
            if sub_allowed not in denied_names and sub_allowed not in allowed_names:
                if sub_allowed == "run_command" and subagent_gated_run_cmd:
                    policies.append(
                        self._researcher_approval_policy(
                            policy, sub_allowed, _approve_researcher_run_command
                        )
                    )
                else:
                    policies.append(policy.allow(sub_allowed))
                allowed_names.add(sub_allowed)
        policies.append(
            policy.deny(
                "*",
                reason=f"Tool is not in the allowlist for role '{role.value}'.",
                name="deny_all",
            )
        )

        agent_hooks: list[Any] = []
        if stop_gate is not None:

            @hooks.stop
            async def _on_stop(data: Any) -> Any:
                resp_text = getattr(data, "response_text", "")
                cont_count = int(getattr(data, "continuation_count", 0))
                allow_stop, reason = await stop_gate(resp_text, cont_count)
                if allow_stop:
                    return types.StopHookResult(decision=types.StopDecision.ALLOW_STOP)
                return types.StopHookResult(
                    decision=types.StopDecision.CONTINUE,
                    reason=reason or "Stage gate requirements are not yet satisfied.",
                )

            agent_hooks.append(_on_stop)

        if pre_write_callback is not None:

            @hooks.pre_tool_call_decide
            async def _materialize_before_write(data: Any) -> Any:
                tname = getattr(data, "name", "")
                args = getattr(data, "args", None)
                if tname in {"edit_file", "create_file"} and isinstance(args, dict):
                    raw_path = _first_present(args, _PATH_ARG_KEYS) or ""
                    if raw_path:
                        rejection = await pre_write_callback(str(raw_path))
                        if rejection:
                            return types.HookResult(allow=False, reason=rejection)
                return types.HookResult(allow=True)

            agent_hooks.append(_materialize_before_write)

        if interaction_callback is not None:

            @hooks.on_interaction
            async def _on_interaction(spec: Any) -> Any:
                spec_questions = getattr(spec, "questions", None) or []
                questions_payload = [
                    {
                        "question": getattr(q, "question", ""),
                        "options": [
                            {"id": getattr(o, "id", ""), "text": getattr(o, "text", "")}
                            for o in (getattr(q, "options", None) or [])
                        ],
                        "is_multi_select": bool(getattr(q, "is_multi_select", False)),
                    }
                    for q in spec_questions
                ]
                answers = await interaction_callback(questions_payload)
                return build_question_hook_result(spec_questions, answers, types)

            agent_hooks.append(_on_interaction)

        pending_calls = _pending_calls if _pending_calls is not None else {}
        recorded_call_ids = _recorded_call_ids if _recorded_call_ids is not None else set()
        loop_detector = ToolLoopDetector()

        @hooks.pre_tool_call_decide
        async def _detect_tool_loop(data: Any) -> Any:
            tname = str(getattr(data, "name", "") or "")
            args = getattr(data, "args", None)
            rejection = loop_detector.check_before_call(tname, args)
            if rejection:
                if event_callback is not None:
                    event_callback(
                        "LOOP_DETECTED",
                        {"tool": tname, "reason": rejection, "role": role.value},
                    )
                return types.HookResult(allow=False, reason=rejection)
            return types.HookResult(allow=True)

        agent_hooks.append(_detect_tool_loop)

        rtk_status = inspect_rtk_status(use_rtk=self.config.workspace.use_rtk)
        wintermute_metrics.record_rtk_status(
            enabled=rtk_status["enabled"],
            found=rtk_status["found"],
            sandbox_accessible=rtk_status["sandbox_accessible"],
        )
        if types.BuiltinTools.RUN_COMMAND in enabled_builtin_tools:
            rtk_enabled = bool(rtk_status["enabled"])
            rtk_found = bool(rtk_status["found"])
            rtk_stats = self._rtk_stats

            @hooks.pre_tool_call_decide
            async def _rewrite_run_command_with_rtk(data: Any) -> Any:
                tname = str(getattr(data, "name", "") or "")
                if tname != types.BuiltinTools.RUN_COMMAND.value:
                    return types.HookResult(allow=True)
                args = getattr(data, "args", None)
                exe = extract_rtk_command_exe(args)
                metric_cmd = exe if exe in RTK_SUPPORTED_EXES else ("none" if not exe else "other")
                if not rtk_enabled:
                    rtk_stats.record("disabled", metric_cmd)
                    wintermute_metrics.record_rtk_rewrite(
                        outcome="disabled", command=metric_cmd, role=role.value
                    )
                    return types.HookResult(allow=True)
                if not rtk_found:
                    rtk_stats.record("missing", metric_cmd)
                    wintermute_metrics.record_rtk_rewrite(
                        outcome="missing", command=metric_cmd, role=role.value
                    )
                    return types.HookResult(allow=True)
                rewritten = maybe_wrap_command_with_rtk(args, rtk_bin="rtk")
                if rewritten:
                    rtk_stats.record("rewritten", metric_cmd)
                    wintermute_metrics.record_rtk_rewrite(
                        outcome="rewritten", command=metric_cmd, role=role.value
                    )
                    cur_span = trace.get_current_span()
                    if cur_span.is_recording():
                        cur_span.add_event(
                            "rtk.rewrite",
                            {"command": metric_cmd, "role": role.value},
                        )
                    return types.HookResult(allow=True, modified_args=rewritten)
                rtk_stats.record("skipped", metric_cmd)
                wintermute_metrics.record_rtk_rewrite(
                    outcome="skipped", command=metric_cmd, role=role.value
                )
                return types.HookResult(allow=True)

            agent_hooks.append(_rewrite_run_command_with_rtk)

        if types.BuiltinTools.RUN_WORKFLOW in enabled_builtin_tools:

            @hooks.pre_tool_call_decide
            async def _guard_run_workflow(data: Any) -> Any:
                tname = str(getattr(data, "name", "") or "")
                if tname != types.BuiltinTools.RUN_WORKFLOW.value:
                    return types.HookResult(allow=True)
                if is_budget_paused is not None and is_budget_paused():
                    return types.HookResult(
                        allow=False,
                        message="PAUSED_BUDGET: Task budget exceeded; wait for additional budget before running workflows.",
                    )
                rejection = validate_run_workflow_args(
                    getattr(data, "args", None),
                    worktree_path=worktree_path,
                )
                if rejection:
                    return types.HookResult(allow=False, message=rejection)
                return types.HookResult(allow=True)

            agent_hooks.append(_guard_run_workflow)

        @hooks.post_tool_call
        async def _on_post_tool_call(data: Any) -> None:
            raw_res = getattr(data, "result", None)
            res_failed = isinstance(raw_res, str) and raw_res.lstrip().startswith("[FAILED]")
            _record_tool_outcome(
                call_id=getattr(data, "id", None),
                tool_name=str(getattr(data, "name", "unknown")),
                err=getattr(data, "error", None),
                role=role.value,
                pending_calls=pending_calls,
                recorded_call_ids=recorded_call_ids,
                event_callback=event_callback,
                loop_detector=loop_detector,
                res_failed=res_failed,
            )

        agent_hooks.append(_on_post_tool_call)

        @hooks.on_tool_error
        async def _on_tool_error(data: Exception) -> str | None:
            call_id = getattr(data, "call_id", None)
            if call_id:
                _record_tool_outcome(
                    call_id=call_id,
                    tool_name=str(getattr(data, "tool_name", "unknown")),
                    err=str(data),
                    role=role.value,
                    pending_calls=pending_calls,
                    recorded_call_ids=recorded_call_ids,
                    event_callback=event_callback,
                    loop_detector=loop_detector,
                )
            return None

        agent_hooks.append(_on_tool_error)

        if self.config.telemetry.enabled:

            @hooks.on_compaction
            async def _on_compaction(step: Any) -> None:
                wintermute_metrics.record_compaction(role=role.value)
                cur_span = trace.get_current_span()
                if cur_span.is_recording():
                    cur_span.add_event(
                        "agent.compaction",
                        {
                            "role": role.value,
                            "step_index": int(getattr(step, "step_index", -1)),
                        },
                    )

            agent_hooks.append(_on_compaction)
            try:
                agent_hooks.extend(_build_otel_hooks(agent_name=role.value))
            except Exception:
                pass

        if model_profile.lightweight:
            agent_behavior = types.AgentBehavior.MINIMAL
        elif (
            interaction_callback is not None
            and types.BuiltinTools.ASK_QUESTION in enabled_builtin_tools
        ):
            agent_behavior = types.AgentBehavior.INTERACTIVE
        else:
            agent_behavior = types.AgentBehavior.AUTONOMOUS

        cap_kwargs: dict[str, Any] = {
            "enabled_tools": enabled_builtin_tools,
            "run_command_config": types.RunCommandConfig(enable_sandbox=True),
            "agent_behavior": agent_behavior,
            "enable_subagents": bool(subagent_configs),
        }
        if (
            self.config.tool_output_max_tokens is not None
            and self.config.tool_output_max_tokens > 0
            and hasattr(types, "ToolOutputTruncationConfig")
        ):
            cap_kwargs["tool_output_truncation_config"] = types.ToolOutputTruncationConfig(
                max_tokens=self.config.tool_output_max_tokens
            )
        if subagent_configs:
            cap_kwargs["allowed_subagents"] = [s.name for s in subagent_configs]
        capabilities = types.CapabilitiesConfig(**cap_kwargs)

        self.config.workspace.app_data_dir.mkdir(parents=True, exist_ok=True)
        retry_cfg = types.RetryConfig(
            api_retry=types.ModelAPIRetryConfig(
                max_retries=self.config.retry.api_max_retries,
                initial_sleep_duration_ms=self.config.retry.api_initial_sleep_ms,
                exponential_multiplier=self.config.retry.api_exponential_multiplier,
                jitter_range=self.config.retry.api_jitter_range,
            ),
            model_output_retry=types.ModelOutputRetryConfig(
                max_retries=self.config.retry.model_output_max_retries,
            ),
        )
        templated_instructions = _build_templated_system_instructions(
            system_instructions, role_cfg.description, types
        )
        common_kwargs: dict[str, Any] = {
            "tools": filtered_tools,
            "workspaces": [worktree_path],
            "skills_paths": skills_paths,
            "policies": policies,
            "hooks": agent_hooks,
            "budget_config": budget_cfg,
            "capabilities": capabilities,
            "app_data_dir": str(self.config.workspace.app_data_dir.resolve()),
            "retry_config": retry_cfg,
        }
        if templated_instructions is not None:
            common_kwargs["system_instructions"] = templated_instructions
        if env_overrides:
            common_kwargs["env"] = dict(env_overrides)
        if response_schema is not None:
            common_kwargs["response_schema"] = response_schema
        if (
            role_cfg.compaction_token_threshold
            and role_cfg.compaction_token_threshold > 0
            and hasattr(types, "CompactionConfig")
        ):
            common_kwargs["compaction_config"] = types.CompactionConfig(
                token_threshold=role_cfg.compaction_token_threshold
            )
        if (
            conversation_id
            and len(conversation_id) >= 32
            and _CONVERSATION_ID_RE.match(conversation_id)
        ):
            self.config.workspace.sessions_dir.mkdir(parents=True, exist_ok=True)
            common_kwargs["conversation_id"] = conversation_id
            common_kwargs["session_continuation_mode"] = (
                types.SessionContinuationMode.CREATE_OR_RESUME
            )
            common_kwargs["save_dir"] = str(self.config.workspace.sessions_dir)
        elif _ephemeral_save_dir:
            common_kwargs["save_dir"] = _ephemeral_save_dir

        if model_profile.provider == "litert":
            model_path = os.path.expanduser(model_profile.model_path or "")
            return LiteRTAgentConfig(model_path=model_path, **common_kwargs)

        if subagent_configs:
            common_kwargs["subagents"] = subagent_configs

        if model_profile.provider == "openai_compat":
            cfg = LocalOpenAIAgentConfig(
                model=model_profile.model,
                base_url=model_profile.base_url or "http://localhost:8000/v1",
                **common_kwargs,
            )
            return cfg.lightweight() if model_profile.lightweight else cfg

        is_vertex = bool(model_profile.provider == "vertex" or model_profile.vertex)
        key_env = model_profile.api_key_env or (None if is_vertex else "GEMINI_API_KEY")
        resolved_api_key = os.environ.get(key_env) if key_env else None
        model_target = _build_model_target(
            model_profile,
            effective_thinking_level=effective_thinking_level,
            is_vertex=is_vertex,
            api_key=resolved_api_key,
            types_mod=types,
        )
        local_kwargs: dict[str, Any] = {
            "model": model_target,
            **common_kwargs,
        }
        if is_vertex:
            local_kwargs["vertex"] = True
            if model_profile.project:
                local_kwargs["project"] = model_profile.project
            if model_profile.location:
                local_kwargs["location"] = model_profile.location
        if resolved_api_key:
            local_kwargs["api_key"] = resolved_api_key
        return LocalAgentConfig(**local_kwargs)

    async def run_stage_turn(
        self,
        *,
        task: Task,
        work_unit: WorkUnit | None,
        role: AgentRole,
        prompt: str,
        tools: Sequence[Callable[..., Any]],
        worktree_path: str,
        read_only: bool = False,
        stop_gate: StopGateCallback | None = None,
        budget_scope: BudgetScope = BudgetScope.LIFETIME,
        model_override: str | None = None,
        thinking_level_override: str | None = None,
        conversation_id: str | None = None,
        pre_write_callback: PreWriteCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
        subagent_tools: dict[str, Sequence[Callable[..., Any]]] | None = None,
        extra_skills: Sequence[str] | None = None,
        exclude_skills: Sequence[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        response_schema: type[Any] | dict[str, Any] | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> StageTurnResult:
        if task.id in self._cancelled_tasks:
            return StageTurnResult(
                response_text="Task cancelled.",
                usage=TokenUsage(),
                stop_reason="CANCELLED",
                disposition=classify_stop_reason("CANCELLED"),
            )

        role_cfg = self.config.agents[role.value]
        model_profile = self.config.models[model_override or role_cfg.model]
        tracer = get_tracer()
        with telemetry_context(session_id=task.id, agent=role.value), tracer.start_as_current_span("wintermute.harness.turn") as span:
            span.set_attribute("wintermute.task_id", task.id)
            if work_unit is not None:
                span.set_attribute("wintermute.work_unit_id", work_unit.id)
            span.set_attribute("gen_ai.agent.name", role.value)
            span.set_attribute("gen_ai.request.model", model_profile.model)
            span.set_attribute("wintermute.model.alias", model_profile.alias)
            span.set_attribute("wintermute.read_only", bool(read_only))
            span.set_attribute("wintermute.budget_scope", budget_scope.value)
            if attachments:
                span.set_attribute("wintermute.attachments.count", len(attachments))
            turn_t0 = time.perf_counter()
            cur_async_task = asyncio.current_task()
            if cur_async_task is not None:
                self._active_turns.setdefault(task.id, set()).add(cur_async_task)
            pending_calls: dict[str, tuple[str, str, float]] = {}
            recorded_call_ids: set[str] = set()
            ephemeral_dir: str | None = None
            if not conversation_id and self.turn_runner is None:
                ephemeral_parent = self.config.workspace.sessions_dir / "ephemeral"
                ephemeral_parent.mkdir(parents=True, exist_ok=True)
                ephemeral_dir = tempfile.mkdtemp(prefix="stage_", dir=str(ephemeral_parent))
            try:
                sdk_cfg = self.build_sdk_agent_config(
                    role=role,
                    tools=tools,
                    worktree_path=worktree_path,
                    read_only=read_only,
                    stop_gate=stop_gate,
                    budget_scope=budget_scope,
                    model_override=model_override,
                    thinking_level_override=thinking_level_override,
                    conversation_id=conversation_id,
                    pre_write_callback=pre_write_callback,
                    interaction_callback=interaction_callback,
                    event_callback=event_callback,
                    subagent_tools=subagent_tools,
                    extra_skills=extra_skills,
                    exclude_skills=exclude_skills,
                    env_overrides=env_overrides,
                    response_schema=response_schema,
                    is_budget_paused=lambda: task.status == TaskStatus.PAUSED_BUDGET,
                    _pending_calls=pending_calls,
                    _recorded_call_ids=recorded_call_ids,
                    _ephemeral_save_dir=ephemeral_dir,
                )

                if self.turn_runner is not None:
                    sdk_types_mod: Any | None = None
                    with contextlib.suppress(ImportError):
                        from google.antigravity import (
                            types as sdk_types_mod,  # type: ignore[import-not-found]
                        )

                    annotated_prompt, media_items = build_attachment_prompt_and_media(
                        prompt,
                        attachments,
                        self.config.workspace.app_data_dir,
                        types_mod=sdk_types_mod,
                    )
                    result = await self.turn_runner(
                        {
                            "task": task,
                            "work_unit": work_unit,
                            "role": role,
                            "prompt": annotated_prompt,
                            "attachments": tuple(attachments),
                            "media_items": media_items,
                            "tools": tools,
                            "worktree_path": worktree_path,
                            "read_only": read_only,
                            "stop_gate": stop_gate,
                            "budget_scope": budget_scope,
                            "model_override": model_override,
                            "thinking_level_override": thinking_level_override,
                            "conversation_id": conversation_id,
                            "pre_write_callback": pre_write_callback,
                            "interaction_callback": interaction_callback,
                            "subagent_tools": subagent_tools,
                            "extra_skills": extra_skills,
                            "exclude_skills": exclude_skills,
                            "env_overrides": env_overrides,
                            "response_schema": response_schema,
                            "sdk_config": sdk_cfg,
                        }
                    )
                    if not result.conversation_id:
                        result.conversation_id = conversation_id
                    if result.disposition == TurnDisposition.COMPLETED and result.stop_reason:
                        result.disposition = classify_stop_reason(result.stop_reason)
                    turn_ms = (time.perf_counter() - turn_t0) * 1000.0
                    _record_turn_telemetry(
                        span,
                        usage=result.usage,
                        stop_reason=result.stop_reason,
                        role=role.value,
                        model_id=result.model_id or model_profile.model,
                        duration_ms=turn_ms,
                    )
                    return result

                from google.antigravity import Agent, types  # type: ignore[import-not-found]

                cur_prompt = prompt
                cur_conv_id = conversation_id
                cur_save_dir = ephemeral_dir
                accumulated_usage = TokenUsage()
                detected_service_tier: str | None = None
                turn_started_iso = utcnow_iso()
                turn_completed_normally = False
                aborted_reason = "interrupted"
                try:
                    for attempt in range(2):
                        if attempt > 0:
                            sdk_cfg = self.build_sdk_agent_config(
                                role=role,
                                tools=tools,
                                worktree_path=worktree_path,
                                read_only=read_only,
                                stop_gate=stop_gate,
                                budget_scope=budget_scope,
                                model_override=model_override,
                                thinking_level_override=thinking_level_override,
                                conversation_id=cur_conv_id,
                                pre_write_callback=pre_write_callback,
                                interaction_callback=interaction_callback,
                                event_callback=event_callback,
                                subagent_tools=subagent_tools,
                                extra_skills=extra_skills,
                                exclude_skills=exclude_skills,
                                env_overrides=env_overrides,
                                response_schema=response_schema,
                                is_budget_paused=lambda: task.status == TaskStatus.PAUSED_BUDGET,
                                _pending_calls=pending_calls,
                                _recorded_call_ids=recorded_call_ids,
                                _ephemeral_save_dir=cur_save_dir,
                            )
                        annotated_prompt, media_items = build_attachment_prompt_and_media(
                            cur_prompt,
                            attachments if attempt == 0 else (),
                            self.config.workspace.app_data_dir,
                            types_mod=types,
                        )
                        chat_payload: Any = (
                            [annotated_prompt, *media_items] if media_items else annotated_prompt
                        )
                        active_conv_id = cur_conv_id
                        try:
                            async with Agent(config=sdk_cfg) as agent:
                                active_conv_id = (
                                    getattr(agent, "conversation_id", None) or cur_conv_id
                                )
                                sb_status = getattr(agent, "sandbox_status", None)
                                if sb_status is not None:
                                    sb_avail = bool(getattr(sb_status, "available", True))
                                    span.set_attribute("wintermute.sandbox.available", sb_avail)
                                    if not sb_avail:
                                        sb_reason = (
                                            getattr(sb_status, "unavailable_reason", None)
                                            or "unknown"
                                        )
                                        span.set_attribute(
                                            "wintermute.sandbox.unavailable_reason", sb_reason
                                        )
                                        _logger.warning(
                                            "OS command sandbox unavailable for role=%s: %s",
                                            role.value,
                                            sb_reason,
                                        )
                                        if event_callback is not None:
                                            event_callback(
                                                "SANDBOX_UNAVAILABLE",
                                                {
                                                    "role": role.value,
                                                    "reason": sb_reason,
                                                },
                                            )

                                baseline_usage, _ = _usage_from_sdk_meta(
                                    getattr(
                                        getattr(agent, "conversation", None),
                                        "total_usage",
                                        None,
                                    )
                                )
                                response: Any = None
                                try:
                                    response = await agent.chat(chat_payload)
                                    self._active_responses.setdefault(task.id, set()).add(response)
                                    try:
                                        text = await stream_chat_response(
                                            response,
                                            event_callback=event_callback,
                                            role=role.value,
                                            worktree_path=worktree_path,
                                            model_id=model_profile.model,
                                            model_alias=model_profile.alias,
                                            work_unit_id=work_unit.id if work_unit else None,
                                            turn_id=f"turn_{id(response)}",
                                            pending_calls=pending_calls,
                                            recorded_call_ids=recorded_call_ids,
                                        )
                                    finally:
                                        active_resps = self._active_responses.get(task.id)
                                        if active_resps is not None:
                                            active_resps.discard(response)
                                            if not active_resps:
                                                self._active_responses.pop(task.id, None)

                                    structured_data = None
                                    if response_schema is not None and hasattr(response, "structured_output"):
                                        structured_data = await response.structured_output()
                                finally:
                                    resp_usage, resp_tier = _usage_from_sdk_meta(
                                        getattr(response, "usage_metadata", None)
                                        if response is not None
                                        else None
                                    )
                                    conv_total, conv_tier = _usage_from_sdk_meta(
                                        getattr(
                                            getattr(agent, "conversation", None),
                                            "total_usage",
                                            None,
                                        )
                                    )
                                    conv_delta = _subtract_usage(conv_total, baseline_usage)
                                    attempt_usage = (
                                        resp_usage
                                        if resp_usage.total_tokens >= conv_delta.total_tokens
                                        and resp_usage.total_tokens > 0
                                        else conv_delta
                                    )
                                    accumulated_usage = accumulated_usage + attempt_usage
                                    detected_service_tier = (
                                        resp_tier or conv_tier or detected_service_tier
                                    )
                                    active_conv_id = (
                                        getattr(agent, "conversation_id", None) or active_conv_id
                                    )

                                raw_stop = getattr(response, "stop_reason", "UNSPECIFIED")
                                stop_reason = (
                                    raw_stop.value
                                    if hasattr(raw_stop, "value")
                                    else str(raw_stop)
                                )
                                resolved_conv_id = (
                                    getattr(agent, "conversation_id", None)
                                    or cur_conv_id
                                )
                                compaction_indices = getattr(
                                    agent.conversation, "compaction_indices", ()
                                )
                                sdk_turns = int(getattr(agent.conversation, "turn_count", 0) or 0)
                                traj_usages = getattr(
                                    agent.conversation, "trajectory_usages", None
                                ) or {}
                                turn_ms = (time.perf_counter() - turn_t0) * 1000.0
                                _record_turn_telemetry(
                                    span,
                                    usage=accumulated_usage,
                                    stop_reason=stop_reason,
                                    role=role.value,
                                    model_id=model_profile.model,
                                    duration_ms=turn_ms,
                                )
                                span.set_attribute(
                                    "wintermute.turn.compaction_count", len(compaction_indices)
                                )
                                span.set_attribute("wintermute.turn.sdk_turns", sdk_turns)
                                if len(traj_usages) > 1:
                                    span.set_attribute(
                                        "wintermute.turn.trajectory_count", len(traj_usages)
                                    )
                                    for traj_id, t_usage in traj_usages.items():
                                        span.add_event(
                                            "subagent.trajectory_usage",
                                            {
                                                "trajectory_id": str(traj_id),
                                                "total_tokens": int(
                                                    getattr(t_usage, "total_token_count", 0) or 0
                                                ),
                                            },
                                        )
                                turn_completed_normally = True
                                return StageTurnResult(
                                    response_text=text,
                                    usage=accumulated_usage,
                                    stop_reason=stop_reason,
                                    model_alias=model_profile.alias,
                                    model_id=model_profile.model,
                                    conversation_id=resolved_conv_id,
                                    structured_output=structured_data,
                                    disposition=classify_stop_reason(stop_reason),
                                    service_tier=detected_service_tier,
                                )
                        except Exception as exc:
                            aborted_reason = type(exc).__name__
                            can_retry = (
                                attempt == 0
                                and task.id not in self._cancelled_tasks
                                and task.status != TaskStatus.WAITING_FOR_INPUT
                                and is_transient_connection_error(exc)
                                and bool(
                                    active_conv_id
                                    and len(active_conv_id) >= 32
                                    and _CONVERSATION_ID_RE.match(active_conv_id)
                                )
                            )
                            if not can_retry:
                                raise
                            _logger.warning(
                                "Transient connection drop for task=%s role=%s conv=%s; retrying turn: %s",
                                task.id,
                                role.value,
                                active_conv_id,
                                exc,
                            )
                            if event_callback is not None:
                                event_callback(
                                    "CONNECTION_RETRYING",
                                    {
                                        "role": role.value,
                                        "work_unit_id": work_unit.id if work_unit else None,
                                        "reason": str(exc)[:200],
                                    },
                                )
                            cur_conv_id = active_conv_id
                            cur_save_dir = None
                            cur_prompt = (
                                "Connection dropped mid-turn; continue and finish from where you left off."
                            )
                            await asyncio.sleep(1.0)
                    raise RuntimeError("Unreachable retry loop exit")
                except asyncio.CancelledError:
                    aborted_reason = "CancelledError"
                    raise
                finally:
                    if not turn_completed_normally and accumulated_usage.total_tokens > 0:
                        turn_ms = (time.perf_counter() - turn_t0) * 1000.0
                        _record_turn_telemetry(
                            span,
                            usage=accumulated_usage,
                            stop_reason=aborted_reason,
                            role=role.value,
                            model_id=model_profile.model,
                            duration_ms=turn_ms,
                        )
                        with contextlib.suppress(BaseException):
                            await asyncio.shield(
                                self._flush_aborted_turn_usage(
                                    task=task,
                                    work_unit=work_unit,
                                    role=role,
                                    model_profile=model_profile,
                                    usage=accumulated_usage,
                                    service_tier=detected_service_tier,
                                    prompt_preview=prompt,
                                    started_at=turn_started_iso,
                                    reason_label=aborted_reason,
                                    event_callback=event_callback,
                                )
                            )
            except Exception as exc:
                record_span_exception(span, exc)
                raise
            finally:
                if ephemeral_dir:
                    shutil.rmtree(ephemeral_dir, ignore_errors=True)
                if cur_async_task is not None:
                    turns = self._active_turns.get(task.id)
                    if turns is not None:
                        turns.discard(cur_async_task)
                        if not turns:
                            self._active_turns.pop(task.id, None)

    async def cancel_task(self, task_id: str) -> None:
        self._cancelled_tasks.add(task_id)
        for resp in list(self._active_responses.get(task_id, ())):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(resp.cancel(), timeout=2.0)
        for t in list(self._active_turns.get(task_id, ())):
            if not t.done():
                t.cancel()

