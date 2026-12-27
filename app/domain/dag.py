"""Pure DAG validation, topological sorting, and scope exclusivity checks."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from app.domain.models import WorkUnit


@dataclass(frozen=True, slots=True)
class WorkUnitScope:
    """Canonical repository and relative pathspec scope owned by a WorkUnit."""

    repo: str
    pathspecs: tuple[str, ...] = ()


def scope_for_work_unit(wu: WorkUnit) -> WorkUnitScope:
    """Derive the canonical `WorkUnitScope` for a WorkUnit."""
    domain = (wu.domain or "").strip()
    norm_scopes = [
        norm for s in wu.file_scopes if (norm := normalize_file_scope(s, domain))
    ]
    if norm_scopes:
        return WorkUnitScope(repo=domain, pathspecs=tuple(norm_scopes))
    if domain == "packages":
        clean_target = normalize_package_target(wu.target)
        if clean_target:
            return WorkUnitScope(repo="packages", pathspecs=(clean_target,))
    return WorkUnitScope(repo=domain, pathspecs=())


def scope_matches_path(scope: WorkUnitScope, rel_path: str) -> bool:
    """Return True if repo-relative `rel_path` falls within `scope`."""
    rel = str(rel_path or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    if not scope.pathspecs:
        return True
    return any(rel == p or rel.startswith(f"{p}/") for p in scope.pathspecs)


def scopes_equal(a: WorkUnitScope, b: WorkUnitScope) -> bool:
    """Return True if two `WorkUnitScope` values cover the same repo and pathspecs."""
    return a.repo == b.repo and set(a.pathspecs) == set(b.pathspecs)


def work_unit_key(wu: WorkUnit) -> str:
    """Return the canonical DAG lookup key for a WorkUnit (`key` if set, else `id`)."""
    return (wu.key or "").strip() or wu.id


class DagValidationError(ValueError):
    """Raised when a submitted WorkUnit DAG fails structural or scope validation."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = [str(e).strip() for e in errors if str(e).strip()]
        summary = "DAG validation failed:\n- " + "\n- ".join(self.errors)
        super().__init__(summary)


def normalize_file_scope(path: str, domain: str = "") -> str:
    """Normalize a relative file/directory scope within `domain`, rejecting `..` traversal."""
    cleaned = str(path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return ""
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Invalid file scope '{path}': parent traversal ('..') is not allowed.")
    clean_domain = (domain or "").strip().strip("/")
    if clean_domain and parts and parts[0] == clean_domain:
        parts = parts[1:]
    return "/".join(parts)


def normalize_package_target(target: str | None) -> str | None:
    if target is None:
        return None
    cleaned = str(target).strip().strip("/")
    if not cleaned:
        return None
    if cleaned.startswith("packages/"):
        cleaned = cleaned[len("packages/") :].strip("/")
    for suffix in ("/package.manifest", "/package.justfile", "/README.md"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip("/")
    return cleaned or None


_normalize_package_target = normalize_package_target


def parse_dirty_paths_from_diff(diff_text: str) -> dict[str, list[str]]:
    """Extract per-repo modified/untracked relative paths from `WorktreePort.get_git_diff()` output."""
    if not diff_text or not diff_text.strip():
        return {}
    by_repo: dict[str, list[str]] = {}
    current_repo: str | None = None
    in_diff_body = False
    for raw_line in diff_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("=== ") and stripped.endswith(" ==="):
            current_repo = stripped[4:-4].strip()
            in_diff_body = False
            continue
        if current_repo is None:
            continue
        if raw_line.startswith("diff --git "):
            in_diff_body = True
            continue
        if in_diff_body or not stripped:
            continue
        if len(raw_line) > 3 and raw_line[2] == " ":
            rel_path = raw_line[3:].strip()
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1].strip()
            rel_path = rel_path.strip('"')
            if rel_path:
                by_repo.setdefault(current_repo, []).append(rel_path)
    return by_repo


def has_dirty_files_in_diff(
    diff_text: str, *, domain: str, target: str | None
) -> bool:
    """Return True when `WorktreePort.get_git_diff()` reports uncommitted files for `(domain, target)`."""
    if not diff_text or not diff_text.strip():
        return False
    clean_pkg = normalize_package_target(target) if domain == "packages" else None
    parsed = parse_dirty_paths_from_diff(diff_text)
    repo_paths = parsed.get(domain, [])
    if clean_pkg is None:
        if repo_paths:
            return True
    else:
        for rel_path in repo_paths:
            if rel_path == clean_pkg or rel_path.startswith(f"{clean_pkg}/"):
                return True

    # Also check diff --git headers in case a section only contains diff hunks without status lines.
    current_repo: str | None = None
    for raw_line in diff_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("=== ") and stripped.endswith(" ==="):
            current_repo = stripped[4:-4].strip()
            continue
        if current_repo == domain and raw_line.startswith("diff --git "):
            if clean_pkg is None or f" a/{clean_pkg}/" in raw_line or f" b/{clean_pkg}/" in raw_line:
                return True
    return False


def file_scopes_overlap(scopes_a: Sequence[str], scopes_b: Sequence[str]) -> bool:
    """Return True if any normalized path in `scopes_a` equals or nests with any in `scopes_b`."""
    for pa in scopes_a:
        if not pa:
            continue
        for pb in scopes_b:
            if not pb:
                continue
            if pa == pb or pa.startswith(f"{pb}/") or pb.startswith(f"{pa}/"):
                return True
    return False


def scopes_overlap(a: WorkUnit, b: WorkUnit) -> bool:
    """Return True if two WorkUnits have overlapping domain/repo or file scopes."""
    dom_a = (a.domain or "").strip()
    dom_b = (b.domain or "").strip()
    if dom_a != dom_b:
        return False

    norm_a = [p for p in (normalize_file_scope(s, dom_a) for s in a.file_scopes) if p]
    norm_b = [p for p in (normalize_file_scope(s, dom_b) for s in b.file_scopes) if p]

    if norm_a and norm_b:
        return file_scopes_overlap(norm_a, norm_b)

    if dom_a == "packages":
        tgt_a = _normalize_package_target(a.target)
        tgt_b = _normalize_package_target(b.target)
        if tgt_a and tgt_b:
            if tgt_a == tgt_b:
                return True
            if norm_a:
                return file_scopes_overlap(norm_a, [tgt_b])
            if norm_b:
                return file_scopes_overlap([tgt_a], norm_b)
            return False
        if tgt_a and norm_b:
            return file_scopes_overlap([tgt_a], norm_b)
        if tgt_b and norm_a:
            return file_scopes_overlap(norm_a, [tgt_b])
        return True

    # Repo-wide scope (empty file_scopes) overlaps with anything in the same domain.
    return True


def _format_scope_desc(unit: WorkUnit) -> str:
    parts = [unit.domain]
    if unit.target:
        parts.append(f"target={unit.target}")
    if unit.file_scopes:
        parts.append(f"file_scopes={unit.file_scopes}")
    return ", ".join(parts)


def validate_dag(
    units: Sequence[WorkUnit],
    *,
    known_domains: Sequence[str] | None = None,
) -> list[WorkUnit]:
    """Validate WorkUnit DAG structure, topological acyclicity, and parallel scope exclusivity.

    Returns the WorkUnits sorted in deterministic topological order (preserving submission
    order for ties). Raises `DagValidationError` on any violation.
    """
    if not units:
        raise DagValidationError(["DAG must contain at least one WorkUnit."])

    errors: list[str] = []
    known_domain_set = {d.strip() for d in known_domains if d.strip()} if known_domains else None
    by_key: dict[str, WorkUnit] = {}
    order_index: dict[str, int] = {}

    for idx, unit in enumerate(units):
        key = (unit.key or "").strip()
        if not key:
            errors.append(f"Node at index {idx} is missing a non-empty 'key'.")
            continue
        if key in by_key:
            errors.append(f"Duplicate key '{key}'.")
            continue
        by_key[key] = unit
        order_index[key] = idx

        dom = (unit.domain or "").strip()
        if not dom:
            errors.append(f"Node '{key}' is missing a non-empty 'domain'.")
        elif known_domain_set is not None and dom not in known_domain_set:
            errors.append(
                f"Node '{key}' has unknown domain '{dom}' (expected one of: {', '.join(sorted(known_domain_set))})."
            )

        for raw_scope in unit.file_scopes:
            try:
                normalize_file_scope(raw_scope, dom)
            except ValueError as exc:
                errors.append(f"Node '{key}': {exc}")

    # Validate depends_on edges
    adj: dict[str, list[str]] = {k: [] for k in by_key}
    in_degree: dict[str, int] = dict.fromkeys(by_key, 0)
    for key, node in by_key.items():
        seen_deps: set[str] = set()
        for dep in node.depends_on:
            dep_key = (dep or "").strip()
            if not dep_key:
                errors.append(f"Node '{key}' contains an empty depends_on entry.")
                continue
            if dep_key == key:
                errors.append(f"Node '{key}' cannot depend on itself.")
                continue
            if dep_key not in by_key:
                errors.append(f"Node '{key}' depends on missing node '{dep_key}'.")
                continue
            if dep_key in seen_deps:
                continue
            seen_deps.add(dep_key)
            adj[dep_key].append(key)
            in_degree[key] += 1

    if errors:
        raise DagValidationError(errors)

    # Kahn's algorithm with deterministic tie-breaking by submission order
    ready = deque(
        sorted((k for k, deg in in_degree.items() if deg == 0), key=lambda k: order_index[k])
    )
    ordered_keys: list[str] = []
    remaining_in = dict(in_degree)
    while ready:
        curr = ready.popleft()
        ordered_keys.append(curr)
        newly_ready = []
        for nxt in adj[curr]:
            remaining_in[nxt] -= 1
            if remaining_in[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            # Merge into ready queue maintaining submission-order determinism
            merged = sorted([*ready, *newly_ready], key=lambda k: order_index[k])
            ready = deque(merged)

    if len(ordered_keys) != len(by_key):
        cyclic = sorted(set(by_key) - set(ordered_keys), key=lambda k: order_index[k])
        errors.append(f"Cycle detected involving node(s): {', '.join(cyclic)}.")
        raise DagValidationError(errors)

    # Transitive ancestors for reachability (dependency path check)
    ancestors: dict[str, set[str]] = {k: set() for k in ordered_keys}
    for k in ordered_keys:
        node = by_key[k]
        for dep in node.depends_on:
            dep_key = dep.strip()
            ancestors[k].add(dep_key)
            ancestors[k].update(ancestors[dep_key])

    # Scope exclusivity for all parallelizable pairs (neither is an ancestor of the other)
    for i, ka in enumerate(ordered_keys):
        na = by_key[ka]
        for kb in ordered_keys[i + 1 :]:
            if ka in ancestors[kb] or kb in ancestors[ka]:
                continue
            nb = by_key[kb]
            if scopes_overlap(na, nb):
                errors.append(
                    f"Scope conflict between parallelizable nodes '{ka}' ({_format_scope_desc(na)}) "
                    f"and '{kb}' ({_format_scope_desc(nb)}): add a 'depends_on' edge or narrow 'file_scopes'."
                )

    if errors:
        raise DagValidationError(errors)

    return [by_key[k] for k in ordered_keys]


def compute_ready_nodes(
    units: Sequence[WorkUnit],
    *,
    completed_keys: set[str],
    active_keys: set[str],
    failed_keys: set[str],
) -> list[WorkUnit]:
    """Return WorkUnits whose dependencies are all in `completed_keys` and are not active/done/failed."""
    excluded = completed_keys | active_keys | failed_keys
    ready: list[WorkUnit] = []
    for unit in units:
        k = work_unit_key(unit)
        if k in excluded:
            continue
        if all(dep in completed_keys for dep in unit.depends_on):
            ready.append(unit)
    return ready


def compute_blocked_downstream(
    units: Sequence[WorkUnit],
    *,
    failed_keys: set[str],
) -> set[str]:
    """Return all WorkUnit keys that transitively depend on any unit in `failed_keys`."""
    if not failed_keys:
        return set()
    blocked: set[str] = set()
    changed = True
    while changed:
        changed = False
        for unit in units:
            k = work_unit_key(unit)
            if k in failed_keys or k in blocked:
                continue
            if any(dep in failed_keys or dep in blocked for dep in unit.depends_on):
                blocked.add(k)
                changed = True
    return blocked
