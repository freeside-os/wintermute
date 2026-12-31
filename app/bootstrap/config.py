"""Hierarchical TOML configuration loader and serializer for Wintermute."""

from __future__ import annotations

import fnmatch
import os
import string
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.domain.cost import DEFAULT_BILLING_TIMEZONE, BudgetPolicy
from app.domain.models import PipelineTemplate, StageKind, StageSpec


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    if isinstance(value, list):
        if value and all(isinstance(item, dict) for item in value):
            items = ", ".join(_format_inline_table(item) for item in value)
            return f"[{items}]"
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return _format_inline_table(value)
    return '""'


def _format_inline_table(table: dict[str, Any]) -> str:
    parts = [f"{_format_toml_key(k)} = {_format_toml_value(v)}" for k, v in table.items()]
    return "{ " + ", ".join(parts) + " }"


def _format_toml_key(key: str) -> str:
    if key.replace("_", "").replace("-", "").isalnum():
        return key
    escaped = key.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def dump_toml(data: dict[str, Any]) -> str:
    """Serialize a nested Python dictionary into readable TOML."""
    lines: list[str] = []

    def _emit_table(table: dict[str, Any], prefix: list[str]) -> None:
        scalars: list[tuple[str, Any]] = []
        subtables: list[tuple[str, dict[str, Any]]] = []
        for k, v in table.items():
            if v is None:
                continue
            if isinstance(v, dict):
                subtables.append((k, v))
            else:
                scalars.append((k, v))

        if prefix and scalars:
            lines.append("[" + ".".join(_format_toml_key(p) for p in prefix) + "]")
        for k, v in scalars:
            lines.append(f"{_format_toml_key(k)} = {_format_toml_value(v)}")
        if prefix and scalars:
            lines.append("")

        for k, sub in subtables:
            _emit_table(sub, [*prefix, k])

    _emit_table(data, [])
    return "\n".join(lines).rstrip() + "\n"


@dataclass(frozen=True, slots=True)
class ModelProfile:
    alias: str
    provider: str
    model: str
    base_url: str | None = None
    api_key_env: str | None = None
    vertex: bool = False
    project: str | None = None
    location: str | None = None
    model_path: str | None = None
    lightweight: bool = False
    service_tier: str | None = None
    max_output_tokens: int | None = None
    input_cost_per_1m: float | None = None
    cached_input_cost_per_1m: float | None = None
    output_cost_per_1m: float | None = None
    thinking_cost_per_1m: float | None = None

    @property
    def has_pricing_override(self) -> bool:
        return any(
            v is not None
            for v in (
                self.input_cost_per_1m,
                self.cached_input_cost_per_1m,
                self.output_cost_per_1m,
                self.thinking_cost_per_1m,
            )
        )

    @property
    def is_local(self) -> bool:
        if self.provider == "litert":
            return True
        if self.provider == "openai_compat" and self.base_url:
            lowered = self.base_url.lower()
            return any(h in lowered for h in ("localhost", "127.0.0.1", "0.0.0.0", ".local", ".ts.net"))
        return False


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    unquoted = _strip_matching_quotes(val)
    if unquoted != val:
        return unquoted
    lowered = val.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if val.isdigit():
        return int(val)
    return val


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes"}


DEFAULT_OTLP_ENDPOINT = "otlp.duck-hamlet.ts.net"


def _parse_yaml_inline_list(raw: str) -> list[Any]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    return [_parse_yaml_scalar(item) for item in inner.split(",") if item.strip()]


def parse_markdown_frontmatter(raw_text: str) -> tuple[dict[str, Any], str]:
    """Parse optional YAML frontmatter (`--- ... ---`) from a markdown file."""
    cleaned = raw_text.lstrip("\ufeff")
    lines = cleaned.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, cleaned.strip()

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break

    if end_idx is None:
        return {}, cleaned.strip()

    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            meta[current_list_key].append(_parse_yaml_scalar(stripped[2:]))
            continue
        if ":" in line:
            key, raw_val = line.split(":", 1)
            key = key.strip()
            val = raw_val.strip()
            if val == "":
                meta[key] = []
                current_list_key = key
            elif val.startswith("[") and val.endswith("]"):
                meta[key] = _parse_yaml_inline_list(val)
                current_list_key = None
            else:
                meta[key] = _parse_yaml_scalar(val)
                current_list_key = None

    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


@dataclass(frozen=True, slots=True)
class AgentRoleConfig:
    role: str
    model: str
    description: str = ""
    agent_file: str | None = None
    max_model_calls: int = 30
    max_tool_calls: int = 60
    max_total_tokens: int = 300_000
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    read_only: bool = False
    thinking_level: str | None = None
    compaction_token_threshold: int | None = None
    skills: tuple[str, ...] = ()
    allowed_subagents: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    denied_tools: tuple[str, ...] = ()
    instructions: str | None = None

    def is_tool_denied(self, tool_name: str) -> bool:
        """Return True when tool_name matches any denied_tools glob pattern."""
        return any(
            fnmatch.fnmatchcase(tool_name, pat)
            for pat in self.denied_tools
            if not pat.startswith("@")
        )

    def is_tool_allowed(self, tool_name: str, *, include_macro_match: bool = False) -> bool:
        """Evaluate allowed_tools / denied_tools glob rules for a tool name."""
        if self.is_tool_denied(tool_name):
            return False
        if not self.allowed_tools:
            return True
        if (
            include_macro_match
            and tool_name.startswith(("rig_", "just_"))
            and any(pat in {"@domain", "@read_only"} for pat in self.allowed_tools)
        ):
            return True
        return any(
            fnmatch.fnmatchcase(tool_name, pat)
            for pat in self.allowed_tools
            if not pat.startswith("@")
        )


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    workspace_root: Path
    worktrees_dir: Path
    sessions_dir: Path
    db_path: Path
    skills_dirs: tuple[Path, ...]
    sub_repos: tuple[str, ...]
    agents_dirs: tuple[Path, ...] = ()
    app_data_dir: Path = Path(".wintermute/appdata")
    use_rtk: bool = True


@dataclass(frozen=True, slots=True)
class RetrySettings:
    api_max_retries: int = 6
    api_initial_sleep_ms: int = 1000
    api_exponential_multiplier: float = 2.0
    api_jitter_range: float = 0.2
    model_output_max_retries: int = 4


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    default_template: str
    domain_defaults: dict[str, str]
    domain_test_targets: dict[str, tuple[str, ...]]
    templates: dict[str, PipelineTemplate]
    domain_verification_validators: dict[str, tuple[str, ...]] = field(default_factory=dict)
    in_turn_orchestration: bool = True

    def verification_validators_for(self, domain: str) -> list[str]:
        """Return verification validators for `domain`, defaulting packages to static verify + build."""
        configured = self.domain_verification_validators.get(domain)
        if configured:
            return list(configured)
        if domain == "packages":
            return ["utils pkg verify", "utils pkg resolve", "build"]
        return list(self.domain_test_targets.get(domain, ()))


@dataclass(frozen=True, slots=True)
class ConcurrencyConfig:
    max_concurrent_tasks: int
    max_concurrent_subagents_per_task: int
    build_locks: dict[str, int]


@dataclass(frozen=True, slots=True)
class CostConfig:
    policy: BudgetPolicy
    pricing_feeds: tuple[str, ...]
    pricing_cache_ttl_hours: int
    billing_timezone: str = DEFAULT_BILLING_TIMEZONE


@dataclass(frozen=True, slots=True)
class MemoryConfig:
    enabled: bool
    embedding_model: str
    embedding_dimensions: int
    auto_prime_limit: int
    consolidate_threshold: int


@dataclass(frozen=True, slots=True)
class SkillDefinition:
    name: str
    description: str
    instructions: str = ""
    path: Path | None = None


@dataclass(frozen=True, slots=True)
class ServerConfig:
    host: str
    port: int
    web_token: str | None = None


@dataclass(frozen=True, slots=True)
class TelemetryConfig:
    enabled: bool = True
    service_name: str = "wintermute"
    otlp_endpoint: str = DEFAULT_OTLP_ENDPOINT
    otlp_protocol: str = "grpc"
    otlp_insecure: bool = True
    export_interval_ms: int = 15_000
    export_timeout_ms: int = 5_000
    system_metrics_enabled: bool = True
    sqlite_instrumentation_enabled: bool = True
    httpx_instrumentation_enabled: bool = True
    logging_enabled: bool = True


@dataclass(frozen=True, slots=True)
class SessionTemplateArg:
    """Argument definition for a parameterized session template."""

    name: str
    label: str
    placeholder: str = ""
    default: str | None = None
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "placeholder": self.placeholder,
            "default": self.default,
            "required": self.required,
        }


def _extract_template_vars(*texts: str | None) -> list[str]:
    """Extract ordered, unique `{var}` placeholder names from template strings."""
    seen: set[str] = set()
    ordered: list[str] = []
    formatter = string.Formatter()
    for text in texts:
        if not text:
            continue
        for _, field_name, _, _ in formatter.parse(text):
            if not field_name:
                continue
            root_name = field_name.split(".", 1)[0].split("[", 1)[0].strip()
            if root_name and root_name not in seen:
                seen.add(root_name)
                ordered.append(root_name)
    return ordered


@dataclass(frozen=True, slots=True)
class SessionTemplate:
    """Reusable parameterized session prompt & execution defaults."""

    name: str
    title: str
    description: str = ""
    prompt: str = ""
    domain: str | None = None
    target: str | None = None
    pipeline_template: str | None = None
    mode: str = "multi"
    skills: tuple[str, ...] = ()
    use_worktree: bool = True
    fast_path: bool = False
    plan_mode: bool = False
    args: tuple[SessionTemplateArg, ...] = ()

    def resolve_args(self, values: Mapping[str, Any] | None = None) -> dict[str, str]:
        """Validate and resolve template arguments against defaults."""
        provided = values or {}
        resolved: dict[str, str] = {}
        missing: list[str] = []
        for arg in self.args:
            raw = provided.get(arg.name)
            val = str(raw).strip() if raw is not None else ""
            if not val and arg.default is not None:
                val = str(arg.default).strip()
            if not val and arg.required:
                missing.append(arg.name)
            resolved[arg.name] = val
        # Also pass through any extra provided keys for flexibility
        for k, v in provided.items():
            key = str(k).strip()
            if key and key not in resolved and v is not None:
                resolved[key] = str(v).strip()
        if missing:
            raise ValueError(
                f"Missing required argument(s) for session template '{self.name}': {', '.join(missing)}"
            )
        return resolved

    def render_prompt(self, values: Mapping[str, Any] | None = None) -> str:
        """Render the prompt template with validated argument values."""
        resolved = self.resolve_args(values)
        return self.prompt.format_map(resolved).strip()

    def render_optional(self, text: str | None, values: Mapping[str, Any] | None = None) -> str | None:
        """Render an optional template field (e.g. `title` or `target`) if present."""
        if not text:
            return None
        resolved = self.resolve_args(values)
        return text.format_map(resolved).strip() or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "prompt": self.prompt,
            "domain": self.domain or "",
            "target": self.target or "",
            "pipeline_template": self.pipeline_template or "",
            "mode": self.mode,
            "skills": list(self.skills),
            "use_worktree": self.use_worktree,
            "fast_path": self.fast_path,
            "plan_mode": self.plan_mode,
            "args": [a.to_dict() for a in self.args],
        }


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    enabled: bool = True
    timeout_seconds: float = 15.0
    max_response_bytes: int = 262_144
    allowed_domains: tuple[str, ...] = ()
    denied_domains: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PackageUpgradeWatchConfig:
    enabled: bool = True
    max_concurrency: int = 6
    request_timeout_seconds: float = 12.0
    include_prereleases: bool = False
    github_token_env: str = "GITHUB_TOKEN"
    auto_trigger: bool = False


@dataclass(frozen=True, slots=True)
class PackageCveWatchConfig:
    enabled: bool = True
    min_severity: str = "high"
    auto_trigger_critical: bool = False


@dataclass(frozen=True, slots=True)
class PackageWatchConfig:
    enabled: bool = True
    interval_hours: float = 24.0
    ignored_packages: tuple[str, ...] = (
        "base-files",
        "base-initramfs",
        "fstools",
        "fspack.py",
    )
    upgrade: PackageUpgradeWatchConfig = field(default_factory=PackageUpgradeWatchConfig)
    cve: PackageCveWatchConfig = field(default_factory=PackageCveWatchConfig)

    @property
    def max_concurrency(self) -> int:
        return self.upgrade.max_concurrency

    @property
    def request_timeout_seconds(self) -> float:
        return self.upgrade.request_timeout_seconds

    @property
    def include_prereleases(self) -> bool:
        return self.upgrade.include_prereleases

    @property
    def github_token_env(self) -> str:
        return self.upgrade.github_token_env

    @property
    def auto_trigger_upgrades(self) -> bool:
        return self.upgrade.auto_trigger

    @property
    def cve_enabled(self) -> bool:
        return self.cve.enabled

    @property
    def cve_interval_hours(self) -> float:
        return self.interval_hours

    @property
    def cve_min_severity(self) -> str:
        return self.cve.min_severity

    @property
    def auto_trigger_critical_cves(self) -> bool:
        return self.cve.auto_trigger_critical


@dataclass(frozen=True, slots=True)
class PRWatchConfig:
    enabled: bool = True
    interval_seconds: float = 60.0
    request_timeout_seconds: float = 10.0
    api_base: str = "https://api.github.com"


@dataclass(slots=True)
class WintermuteConfig:
    workspace: WorkspaceConfig
    pipeline: PipelineConfig
    concurrency: ConcurrencyConfig
    cost: CostConfig
    models: dict[str, ModelProfile]
    agents: dict[str, AgentRoleConfig]
    memory: MemoryConfig
    server: ServerConfig
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    package_watch: PackageWatchConfig = field(default_factory=PackageWatchConfig)
    pr_watch: PRWatchConfig = field(default_factory=PRWatchConfig)
    retry: RetrySettings = field(default_factory=RetrySettings)
    tool_output_max_tokens: int | None = 16_000
    skills: dict[str, SkillDefinition] = field(default_factory=dict)
    session_templates: dict[str, SessionTemplate] = field(default_factory=dict)
    raw_data: dict[str, Any] = field(default_factory=dict)
    default_toml_path: Path = Path("wintermute/wintermute.toml")
    override_toml_path: Path = Path(".wintermute/config.toml")

    def resolve_skill(self, name: str) -> SkillDefinition | None:
        return self.skills.get(name)

    def resolve_skills_for_stage(
        self,
        *,
        role: str | None = None,
        explicit_skills: Sequence[str] = (),
    ) -> list[SkillDefinition]:
        """Resolve skills for a turn: explicit WorkUnit skills, else the role's declared skills."""
        resolved: list[SkillDefinition] = []
        seen: set[str] = set()

        def _add(skill_name: str) -> None:
            if skill_name in seen:
                return
            skill = self.skills.get(skill_name)
            if skill is not None:
                resolved.append(skill)
                seen.add(skill_name)

        for skill_name in explicit_skills:
            _add(skill_name)

        if not explicit_skills and role:
            role_cfg = self.agents.get(role)
            if role_cfg:
                for skill_name in role_cfg.skills:
                    _add(skill_name)

        return resolved

    def resolve_template_for_domain(self, domain: str | None, override: str | None = None) -> PipelineTemplate:
        name = override or (self.pipeline.domain_defaults.get(domain or "") if domain else None) or self.pipeline.default_template
        if name not in self.pipeline.templates:
            name = self.pipeline.default_template
        return self.pipeline.templates[name]

    def _find_agent_files(self, role: str, agent_file: str | None = None) -> list[Path]:
        """Return matching agent definition files ordered from lowest to highest priority."""
        role_cfg = self.agents.get(role)
        filename = agent_file or (role_cfg.agent_file if role_cfg else None) or f"{role}.md"
        return _collect_agent_files(
            filename=filename,
            agents_dirs=self.workspace.agents_dirs,
            workspace_root=self.workspace.workspace_root,
        )

    def resolve_agent_instructions(self, role: str) -> str | None:
        """Resolve per-role markdown body (without frontmatter) from agents_dirs or explicit agent_file."""
        files = self._find_agent_files(role)
        for path in reversed(files):
            _, body = parse_markdown_frontmatter(path.read_text(encoding="utf-8"))
            if body:
                return body
        return None

    def reload(self) -> WintermuteConfig:
        """Reload configuration from wintermute.toml and .wintermute/config.toml in place."""
        reloaded = load_config(
            workspace_root=self.workspace.workspace_root,
            default_toml_path=self.default_toml_path,
            override_toml_path=self.override_toml_path,
        )
        self.workspace = reloaded.workspace
        self.pipeline = reloaded.pipeline
        self.concurrency = reloaded.concurrency
        self.cost = reloaded.cost
        self.models = reloaded.models
        self.agents = reloaded.agents
        self.memory = reloaded.memory
        self.server = reloaded.server
        self.telemetry = reloaded.telemetry
        self.network = reloaded.network
        self.package_watch = reloaded.package_watch
        self.pr_watch = reloaded.pr_watch
        self.retry = reloaded.retry
        self.tool_output_max_tokens = reloaded.tool_output_max_tokens
        self.skills = reloaded.skills
        self.session_templates = reloaded.session_templates
        self.raw_data = reloaded.raw_data
        return self

    def save_override_raw(self, raw_toml_text: str) -> None:
        tomllib.loads(raw_toml_text)
        self.override_toml_path.parent.mkdir(parents=True, exist_ok=True)
        self.override_toml_path.write_text(raw_toml_text, encoding="utf-8")
        self.reload()

    def save_override_dict(self, updates: dict[str, Any]) -> None:
        existing: dict[str, Any] = {}
        if self.override_toml_path.is_file():
            with open(self.override_toml_path, "rb") as f:
                existing = tomllib.load(f)
        merged = _deep_merge(existing, updates)
        self.save_override_raw(dump_toml(merged))


def _detect_workspace_root(workspace_root: str | Path | None = None) -> Path:
    if workspace_root:
        return Path(workspace_root).resolve()
    env_root = os.environ.get("FREESIDE_WORKSPACE_ROOT") or os.environ.get("WINTERMUTE_WORKSPACE_ROOT")
    if env_root:
        return Path(env_root).resolve()
    cwd = Path.cwd().resolve()
    if cwd.name == "wintermute" and (
        (cwd.parent / "freeside.toml").exists() or (cwd.parent / "justfile").exists()
    ):
        return cwd.parent
    return cwd


def _resolve_rel(root: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (root / p).resolve()


def _collect_agent_files(
    *,
    filename: str,
    agents_dirs: tuple[Path, ...],
    workspace_root: Path,
) -> list[Path]:
    candidate_path = Path(filename)
    if candidate_path.is_absolute():
        return [candidate_path] if candidate_path.is_file() else []

    found: list[Path] = []
    seen: set[Path] = set()
    for agents_dir in agents_dirs:
        p = (agents_dir / candidate_path).resolve()
        if p.is_file() and p not in seen:
            found.append(p)
            seen.add(p)
    if not found:
        ws_candidate = (workspace_root / candidate_path).resolve()
        if ws_candidate.is_file():
            found.append(ws_candidate)
    return found


def _resolve_bundled_dirs(
    root: Path,
    raw_dirs: Sequence[str],
    bundled_rel: str,
    bundled_dir: Path,
) -> tuple[Path, ...]:
    resolved: list[Path] = []
    for raw_dir in raw_dirs:
        candidate = _resolve_rel(root, raw_dir)
        if not candidate.exists() and raw_dir == bundled_rel and bundled_dir.is_dir():
            candidate = bundled_dir.resolve()
        resolved.append(candidate)
    return tuple(resolved)


def _load_skills(skills_dirs: tuple[Path, ...]) -> dict[str, SkillDefinition]:
    skills: dict[str, SkillDefinition] = {}
    for skills_dir in skills_dirs:
        if not skills_dir.is_dir():
            continue
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            fm, body = parse_markdown_frontmatter(skill_md.read_text(encoding="utf-8"))
            name = str(fm.get("name") or skill_md.parent.name)
            skills[name] = SkillDefinition(
                name=name,
                description=str(fm.get("description", "")),
                instructions=body,
                path=skill_md,
            )
    return skills


def _load_agent_frontmatter(
    *,
    role_name: str,
    agent_file: str | None,
    agents_dirs: tuple[Path, ...],
    workspace_root: Path,
) -> tuple[dict[str, Any], str | None]:
    filename = agent_file or f"{role_name}.md"
    files = _collect_agent_files(
        filename=filename,
        agents_dirs=agents_dirs,
        workspace_root=workspace_root,
    )
    meta: dict[str, Any] = {}
    resolved_body: str | None = None
    for path in files:
        fm, body = parse_markdown_frontmatter(path.read_text(encoding="utf-8"))
        meta.update(fm)
        if body:
            resolved_body = body
    return meta, resolved_body


def _parse_stage(item: dict[str, Any]) -> StageSpec:
    return StageSpec(
        name=str(item["name"]),
        kind=StageKind(item.get("kind", "agent")),
        role=item.get("role"),
        validators=tuple(item.get("validators", ())),
        require_file_edits=bool(item.get("require_file_edits", False)),
        pass_git_diff=bool(item.get("pass_git_diff", False)),
        skip_next_gate_if_unmodified=bool(item.get("skip_next_gate_if_unmodified", False)),
        run_only_on_failure=bool(item.get("run_only_on_failure", False)),
        attach_build_logs=bool(item.get("attach_build_logs", False)),
        read_only=bool(item.get("read_only", False)),
        on_fail_goto=item.get("on_fail_goto"),
        on_complete_goto=item.get("on_complete_goto"),
        capture_knowledge=bool(item.get("capture_knowledge", False)),
        instruction_hint=str(item.get("instruction_hint", "")),
    )


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and (
        (value[0] == '"' and value[-1] == '"') or (value[0] == "'" and value[-1] == "'")
    ):
        return value[1:-1]
    return value


def load_dotenv_files(workspace_root: Path, *, override: bool = False) -> list[Path]:
    """Load environment variables from workspace `.env` files if present."""
    candidates = (
        workspace_root / ".env",
        workspace_root / ".wintermute" / ".env",
        workspace_root / "wintermute" / ".env",
    )
    loaded: list[Path] = []
    try:
        from dotenv import load_dotenv
    except ImportError:
        load_dotenv = None  # type: ignore[assignment]

    for env_path in candidates:
        if not env_path.is_file():
            continue
        if load_dotenv is not None:
            load_dotenv(dotenv_path=env_path, override=override)
        else:
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key and (override or key not in os.environ):
                    os.environ[key] = _strip_matching_quotes(val.strip())
        loaded.append(env_path)
    return loaded


def load_config(
    workspace_root: str | Path | None = None,
    default_toml_path: str | Path | None = None,
    override_toml_path: str | Path | None = None,
) -> WintermuteConfig:
    """Load hierarchical TOML configuration from wintermute.toml + .wintermute/config.toml."""
    root = _detect_workspace_root(workspace_root)
    load_dotenv_files(root)
    default_path = Path(default_toml_path) if default_toml_path else (root / "wintermute" / "wintermute.toml")
    if not default_path.exists():
        # Fallback relative to this file when invoked from installed package
        pkg_default = Path(__file__).resolve().parents[2] / "wintermute.toml"
        if pkg_default.exists():
            default_path = pkg_default

    override_path = Path(override_toml_path) if override_toml_path else (root / ".wintermute" / "config.toml")

    data: dict[str, Any] = {}
    if default_path.is_file():
        with open(default_path, "rb") as f:
            data = tomllib.load(f)
    if override_path.is_file():
        with open(override_path, "rb") as f:
            data = _deep_merge(data, tomllib.load(f))

    ws_raw = data.get("workspace", {})
    resolved_agents_dirs = _resolve_bundled_dirs(
        root,
        ws_raw.get("agents_dirs", ["wintermute/agents", ".wintermute/agents"]),
        "wintermute/agents",
        default_path.parent / "agents",
    )
    resolved_skills_dirs = _resolve_bundled_dirs(
        root,
        ws_raw.get("skills_dirs", ["wintermute/skills", ".wintermute/skills"]),
        "wintermute/skills",
        default_path.parent / "skills",
    )

    raw_tool_max_tokens = ws_raw.get("tool_output_max_tokens", 16_000)
    tool_output_max_tokens = (
        int(raw_tool_max_tokens) if raw_tool_max_tokens is not None else None
    )

    workspace = WorkspaceConfig(
        workspace_root=root,
        worktrees_dir=_resolve_rel(root, ws_raw.get("worktrees_dir", ".wintermute/worktrees")),
        sessions_dir=_resolve_rel(root, ws_raw.get("sessions_dir", ".wintermute/sessions")),
        db_path=_resolve_rel(root, ws_raw.get("db_path", ".wintermute/wintermute.db")),
        agents_dirs=resolved_agents_dirs,
        skills_dirs=resolved_skills_dirs,
        sub_repos=tuple(ws_raw.get("sub_repos", ["bootstrap", "packages", "straylight", "docs", "wintermute", "installer", "fstools"])),
        app_data_dir=_resolve_rel(root, ws_raw.get("app_data_dir", ".wintermute/appdata")),
        use_rtk=bool(ws_raw.get("use_rtk", True)),
    )

    pipe_raw = data.get("pipeline", {})
    templates: dict[str, PipelineTemplate] = {}
    for tpl_name, tpl_dict in pipe_raw.get("templates", {}).items():
        templates[tpl_name] = PipelineTemplate(
            name=tpl_name,
            description=str(tpl_dict.get("description", "")),
            max_retries_per_gate=int(tpl_dict.get("max_retries_per_gate", 3)),
            stages=tuple(_parse_stage(s) for s in tpl_dict.get("stages", [])),
        )
    pipeline = PipelineConfig(
        default_template=str(pipe_raw.get("default_template", "standard_change")),
        domain_defaults=dict(pipe_raw.get("domain_defaults", {})),
        domain_test_targets={k: tuple(v) for k, v in pipe_raw.get("domain_test_targets", {}).items()},
        domain_verification_validators={
            k: tuple(v) for k, v in pipe_raw.get("domain_verification_validators", {}).items()
        },
        templates=templates,
        in_turn_orchestration=bool(pipe_raw.get("in_turn_orchestration", True)),
    )

    conc_raw = data.get("concurrency", {})
    concurrency = ConcurrencyConfig(
        max_concurrent_tasks=int(os.environ.get("WINTERMUTE_MAX_CONCURRENT_TASKS", conc_raw.get("max_concurrent_tasks", 2))),
        max_concurrent_subagents_per_task=int(conc_raw.get("max_concurrent_subagents_per_task", 3)),
        build_locks={str(k): int(v) for k, v in conc_raw.get("build_locks", {}).items()},
    )

    cost_raw = data.get("cost", {})
    raw_billing_tz = (
        os.environ.get("WINTERMUTE_BILLING_TIMEZONE")
        or cost_raw.get("billing_timezone")
        or DEFAULT_BILLING_TIMEZONE
    )
    cost = CostConfig(
        policy=BudgetPolicy(
            max_task_usd=float(os.environ.get("WINTERMUTE_MAX_TASK_USD", cost_raw.get("max_task_usd", 5.0))),
            max_daily_usd=float(os.environ.get("WINTERMUTE_MAX_DAILY_USD", cost_raw.get("max_daily_usd", 25.0))),
            pause_on_budget_exceeded=bool(cost_raw.get("pause_on_budget_exceeded", True)),
        ),
        pricing_feeds=tuple(cost_raw.get("pricing_feeds", [])),
        pricing_cache_ttl_hours=int(cost_raw.get("pricing_cache_ttl_hours", 24)),
        billing_timezone=str(raw_billing_tz).strip() or DEFAULT_BILLING_TIMEZONE,
    )

    models: dict[str, ModelProfile] = {}
    for alias, m_dict in data.get("models", {}).items():
        if not isinstance(m_dict, dict):
            continue
        p_sub = m_dict.get("pricing") if isinstance(m_dict.get("pricing"), dict) else {}

        def _opt_float(key: str, alt_key: str = "", _m: dict[str, Any] = m_dict, _p: dict[str, Any] = p_sub) -> float | None:
            raw_v = _m.get(key)
            if raw_v is None and alt_key:
                raw_v = _p.get(alt_key)
            if raw_v is None:
                raw_v = _p.get(key)
            return float(raw_v) if raw_v is not None else None

        raw_max_out = m_dict.get("max_output_tokens")
        models[alias] = ModelProfile(
            alias=alias,
            provider=str(m_dict.get("provider", "gemini")),
            model=str(m_dict.get("model", "gemini-4-hydrogen")),
            base_url=m_dict.get("base_url"),
            api_key_env=m_dict.get("api_key_env"),
            vertex=bool(m_dict.get("vertex", False)),
            project=m_dict.get("project"),
            location=m_dict.get("location"),
            model_path=m_dict.get("model_path"),
            lightweight=bool(m_dict.get("lightweight", False)),
            service_tier=(
                str(m_dict["service_tier"]).strip().lower()
                if m_dict.get("service_tier") is not None
                else None
            ),
            max_output_tokens=int(raw_max_out) if raw_max_out is not None else None,
            input_cost_per_1m=_opt_float("input_cost_per_1m", "input"),
            cached_input_cost_per_1m=_opt_float("cached_input_cost_per_1m", "cache_read"),
            output_cost_per_1m=_opt_float("output_cost_per_1m", "output"),
            thinking_cost_per_1m=_opt_float("thinking_cost_per_1m", "thinking"),
        )

    agents: dict[str, AgentRoleConfig] = {}
    for role_name, a_dict in data.get("agents", {}).items():
        agent_file = a_dict.get("agent_file")
        fm, instructions_body = _load_agent_frontmatter(
            role_name=role_name,
            agent_file=agent_file,
            agents_dirs=workspace.agents_dirs,
            workspace_root=root,
        )
        raw_thinking = (
            a_dict.get("thinking_level")
            if a_dict.get("thinking_level") is not None
            else fm.get("thinking_level")
        )
        raw_compaction = (
            a_dict.get("compaction_token_threshold")
            if a_dict.get("compaction_token_threshold") is not None
            else fm.get("compaction_token_threshold")
        )
        agents[role_name] = AgentRoleConfig(
            role=role_name,
            model=str(a_dict.get("model", "hydrogen")),
            description=str(fm.get("description", a_dict.get("description", ""))),
            agent_file=agent_file,
            max_model_calls=int(a_dict.get("max_model_calls", 30)),
            max_tool_calls=int(a_dict.get("max_tool_calls", 60)),
            max_total_tokens=int(a_dict.get("max_total_tokens", 300_000)),
            max_input_tokens=(
                int(a_dict["max_input_tokens"])
                if a_dict.get("max_input_tokens") is not None
                else None
            ),
            max_output_tokens=(
                int(a_dict["max_output_tokens"])
                if a_dict.get("max_output_tokens") is not None
                else None
            ),
            read_only=bool(fm.get("read_only", a_dict.get("read_only", False))),
            thinking_level=str(raw_thinking).strip() if raw_thinking is not None else None,
            compaction_token_threshold=(
                int(raw_compaction) if raw_compaction is not None else None
            ),
            skills=tuple(
                str(x) for x in fm.get("skills", a_dict.get("skills", ()))
            ),
            allowed_subagents=tuple(
                str(x) for x in fm.get("allowed_subagents", a_dict.get("allowed_subagents", ()))
            ),
            allowed_tools=tuple(
                str(x) for x in fm.get("allowed_tools", a_dict.get("allowed_tools", ()))
            ),
            denied_tools=tuple(
                str(x) for x in fm.get("denied_tools", a_dict.get("denied_tools", ()))
            ),
            instructions=instructions_body,
        )

    mem_raw = data.get("memory", {})
    memory = MemoryConfig(
        enabled=bool(mem_raw.get("enabled", True)),
        embedding_model=str(mem_raw.get("embedding_model", "gemini-embedding-001")),
        embedding_dimensions=int(mem_raw.get("embedding_dimensions", 768)),
        auto_prime_limit=int(mem_raw.get("auto_prime_limit", 4)),
        consolidate_threshold=int(mem_raw.get("consolidate_threshold", 5)),
    )

    srv_raw = data.get("server", {})
    raw_token = os.environ.get("WINTERMUTE_WEB_TOKEN") or srv_raw.get("token")
    server = ServerConfig(
        host=str(os.environ.get("WINTERMUTE_HOST", srv_raw.get("host", "127.0.0.1"))),
        port=int(os.environ.get("WINTERMUTE_PORT", srv_raw.get("port", 8420))),
        web_token=str(raw_token).strip() if raw_token and str(raw_token).strip() else None,
    )

    tel_raw = data.get("telemetry", {})
    if _env_bool("OTEL_SDK_DISABLED", default=False):
        tel_enabled = False
    elif os.environ.get("WINTERMUTE_OTEL_ENABLED") is not None:
        tel_enabled = _env_bool("WINTERMUTE_OTEL_ENABLED")
    else:
        tel_enabled = bool(tel_raw.get("enabled", True))
    if os.environ.get("WINTERMUTE_OTLP_INSECURE") is not None:
        tel_insecure = _env_bool("WINTERMUTE_OTLP_INSECURE")
    elif os.environ.get("OTEL_EXPORTER_OTLP_INSECURE") is not None:
        tel_insecure = _env_bool("OTEL_EXPORTER_OTLP_INSECURE")
    else:
        tel_insecure = bool(tel_raw.get("otlp_insecure", True))
    telemetry = TelemetryConfig(
        enabled=tel_enabled,
        service_name=str(
            os.environ.get("WINTERMUTE_OTEL_SERVICE_NAME")
            or os.environ.get("OTEL_SERVICE_NAME")
            or tel_raw.get("service_name", "wintermute")
        ),
        otlp_endpoint=str(
            os.environ.get("WINTERMUTE_OTLP_ENDPOINT")
            or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or tel_raw.get("otlp_endpoint", DEFAULT_OTLP_ENDPOINT)
        ).strip(),
        otlp_protocol=str(
            os.environ.get("WINTERMUTE_OTLP_PROTOCOL")
            or os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL")
            or tel_raw.get("otlp_protocol", "grpc")
        ).strip().lower(),
        otlp_insecure=tel_insecure,
        export_interval_ms=int(tel_raw.get("export_interval_ms", 15_000)),
        export_timeout_ms=int(tel_raw.get("export_timeout_ms", 5_000)),
        system_metrics_enabled=bool(tel_raw.get("system_metrics_enabled", True)),
        sqlite_instrumentation_enabled=bool(tel_raw.get("sqlite_instrumentation_enabled", True)),
        httpx_instrumentation_enabled=bool(tel_raw.get("httpx_instrumentation_enabled", True)),
        logging_enabled=bool(tel_raw.get("logging_enabled", True)),
    )

    net_raw = data.get("network", {})
    network = NetworkConfig(
        enabled=bool(net_raw.get("enabled", True)),
        timeout_seconds=float(net_raw.get("timeout_seconds", 15.0)),
        max_response_bytes=int(net_raw.get("max_response_bytes", 262_144)),
        allowed_domains=tuple(str(x).strip() for x in net_raw.get("allowed_domains", ()) if str(x).strip()),
        denied_domains=tuple(str(x).strip() for x in net_raw.get("denied_domains", ()) if str(x).strip()),
    )

    retry_raw = data.get("retry", {})
    retry = RetrySettings(
        api_max_retries=int(retry_raw.get("api_max_retries", 6)),
        api_initial_sleep_ms=int(retry_raw.get("api_initial_sleep_ms", 1000)),
        api_exponential_multiplier=float(retry_raw.get("api_exponential_multiplier", 2.0)),
        api_jitter_range=float(retry_raw.get("api_jitter_range", 0.2)),
        model_output_max_retries=int(retry_raw.get("model_output_max_retries", 4)),
    )

    pw_raw = data.get("package_watch", {})
    pw_upgrade_raw = pw_raw.get("upgrade", {}) if isinstance(pw_raw, dict) else {}
    pw_cve_raw = pw_raw.get("cve", {}) if isinstance(pw_raw, dict) else {}

    if os.environ.get("WINTERMUTE_PACKAGE_WATCH_ENABLED") is not None:
        pw_enabled = _env_bool("WINTERMUTE_PACKAGE_WATCH_ENABLED")
    else:
        pw_enabled = bool(pw_raw.get("enabled", True))
    pw_interval_env = os.environ.get("WINTERMUTE_PACKAGE_WATCH_INTERVAL_HOURS")
    pw_interval_hours = (
        float(pw_interval_env)
        if pw_interval_env is not None
        else float(pw_raw.get("interval_hours", pw_upgrade_raw.get("interval_hours", 24.0)))
    )
    pw_ignored_raw = pw_raw.get(
        "ignored_packages",
        ("base-files", "base-initramfs", "fstools", "fspack.py"),
    )
    upgrade_cfg = PackageUpgradeWatchConfig(
        enabled=bool(pw_upgrade_raw.get("enabled", True)),
        max_concurrency=max(
            1, int(pw_upgrade_raw.get("max_concurrency", pw_raw.get("max_concurrency", 6)))
        ),
        request_timeout_seconds=max(
            1.0,
            float(
                pw_upgrade_raw.get(
                    "request_timeout_seconds", pw_raw.get("request_timeout_seconds", 12.0)
                )
            ),
        ),
        include_prereleases=bool(
            pw_upgrade_raw.get("include_prereleases", pw_raw.get("include_prereleases", False))
        ),
        github_token_env=str(
            pw_upgrade_raw.get("github_token_env", pw_raw.get("github_token_env", "GITHUB_TOKEN"))
        ).strip()
        or "GITHUB_TOKEN",
        auto_trigger=bool(
            pw_upgrade_raw.get("auto_trigger", pw_raw.get("auto_trigger_upgrades", False))
        ),
    )
    cve_cfg = PackageCveWatchConfig(
        enabled=bool(pw_cve_raw.get("enabled", pw_raw.get("cve_enabled", True))),
        min_severity=str(
            pw_cve_raw.get("min_severity", pw_raw.get("cve_min_severity", "high"))
        )
        .strip()
        .lower()
        or "high",
        auto_trigger_critical=bool(
            pw_cve_raw.get(
                "auto_trigger_critical", pw_raw.get("auto_trigger_critical_cves", False)
            )
        ),
    )
    package_watch = PackageWatchConfig(
        enabled=pw_enabled,
        interval_hours=max(0.1, pw_interval_hours),
        ignored_packages=tuple(str(x).strip() for x in pw_ignored_raw if str(x).strip()),
        upgrade=upgrade_cfg,
        cve=cve_cfg,
    )

    skills = _load_skills(workspace.skills_dirs)

    sessions_raw = data.get("sessions", {})
    raw_sess_templates = sessions_raw.get("templates", {}) if isinstance(sessions_raw, dict) else {}
    session_templates: dict[str, SessionTemplate] = {}
    if isinstance(raw_sess_templates, dict):
        for tpl_name, tpl_dict in raw_sess_templates.items():
            if not isinstance(tpl_dict, dict):
                continue
            prompt_tpl = str(tpl_dict.get("prompt") or "").strip()
            if not prompt_tpl:
                continue
            title_tpl = str(tpl_dict.get("title") or tpl_name.replace("_", " ").title()).strip()
            target_tpl = str(tpl_dict.get("target") or "").strip() or None
            args_meta = tpl_dict.get("args", {})
            if not isinstance(args_meta, dict):
                args_meta = {}
            var_names = _extract_template_vars(prompt_tpl, title_tpl, target_tpl)
            for extra_var in args_meta:
                if str(extra_var) not in var_names:
                    var_names.append(str(extra_var))
            parsed_args: list[SessionTemplateArg] = []
            for vname in var_names:
                meta = args_meta.get(vname, {})
                if not isinstance(meta, dict):
                    meta = {}
                default_val = meta.get("default")
                parsed_args.append(
                    SessionTemplateArg(
                        name=vname,
                        label=str(meta.get("label") or vname.replace("_", " ").title()),
                        placeholder=str(meta.get("placeholder") or ""),
                        default=str(default_val) if default_val is not None else None,
                        required=bool(meta.get("required", default_val is None)),
                    )
                )
            raw_skills = tpl_dict.get("skills") or ()
            tpl_skills = (
                tuple(str(s).strip() for s in raw_skills if str(s).strip())
                if isinstance(raw_skills, (list, tuple))
                else ()
            )
            session_templates[str(tpl_name)] = SessionTemplate(
                name=str(tpl_name),
                title=title_tpl,
                description=str(tpl_dict.get("description") or "").strip(),
                prompt=prompt_tpl,
                domain=str(tpl_dict.get("domain") or "").strip() or None,
                target=target_tpl,
                pipeline_template=str(tpl_dict.get("pipeline_template") or "").strip() or None,
                mode=str(tpl_dict.get("mode") or "multi").strip().lower() or "multi",
                skills=tpl_skills,
                use_worktree=bool(tpl_dict.get("use_worktree", True)),
                fast_path=bool(tpl_dict.get("fast_path", False)),
                plan_mode=bool(tpl_dict.get("plan_mode", False)),
                args=tuple(parsed_args),
            )

    prw_raw = data.get("pr_watch", {})
    if not isinstance(prw_raw, dict):
        prw_raw = {}
    if os.environ.get("WINTERMUTE_PR_WATCH_ENABLED") is not None:
        prw_enabled = _env_bool("WINTERMUTE_PR_WATCH_ENABLED")
    else:
        prw_enabled = bool(prw_raw.get("enabled", True))
    prw_interval_env = os.environ.get("WINTERMUTE_PR_WATCH_INTERVAL_SECONDS")
    prw_interval_seconds = (
        float(prw_interval_env)
        if prw_interval_env is not None
        else float(prw_raw.get("interval_seconds", 60.0))
    )
    pr_watch = PRWatchConfig(
        enabled=prw_enabled,
        interval_seconds=max(1.0, prw_interval_seconds),
        request_timeout_seconds=max(
            1.0, float(prw_raw.get("request_timeout_seconds", 10.0))
        ),
        api_base=str(prw_raw.get("api_base", "https://api.github.com")).rstrip("/")
        or "https://api.github.com",
    )

    return WintermuteConfig(
        workspace=workspace,
        pipeline=pipeline,
        concurrency=concurrency,
        cost=cost,
        models=models,
        agents=agents,
        memory=memory,
        server=server,
        telemetry=telemetry,
        network=network,
        package_watch=package_watch,
        pr_watch=pr_watch,
        retry=retry,
        tool_output_max_tokens=tool_output_max_tokens,
        skills=skills,
        session_templates=session_templates,
        raw_data=data,
        default_toml_path=default_path,
        override_toml_path=override_path,
    )

