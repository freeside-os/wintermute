"""WorkUnit execution state machine & pure DAG readiness evaluation.

Strictly separated from Session (Task) lifecycle:
- WorkUnitStatus has 8 pure execution states (no session-level mirror states like
  PAUSED_BUDGET or WAITING_FOR_INPUT, no stored BLOCKED, no SUPERSEDED zombie rows).
- Dependency blocking is derived dynamically from `depends_on` so downstream units
  can never remain stuck in a stale BLOCKED state once upstream completes.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from app.domain.models import WorkUnit, WorkUnitStatus
from app.domain.session_state_machine import StateTransitionError


class WorkUnitOutcomeKind(StrEnum):
    """Typed upward signal emitted by PipelineEngine to the Session layer."""

    COMPLETED = "completed"
    ESCALATED = "escalated"
    BUDGET_EXCEEDED = "budget_exceeded"
    AWAITING_INPUT = "awaiting_input"
    PAUSED = "paused"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkUnitReadiness(StrEnum):
    """Derived scheduling readiness of a WorkUnit within its session DAG."""

    RUNNABLE = "runnable"
    WAITING_ON_DEPS = "waiting_on_deps"
    BLOCKED_BY_UPSTREAM = "blocked_by_upstream"
    ACTIVE = "active"
    ESCALATED = "escalated"
    TERMINAL = "terminal"


_LEGACY_WU_STATUS_MAP: Final[dict[str, WorkUnitStatus]] = {
    "COMMITTED": WorkUnitStatus.COMPLETED,
    "RESOLVED": WorkUnitStatus.COMPLETED,
    "PAUSED_BUDGET": WorkUnitStatus.PAUSED,
    "WAITING_FOR_INPUT": WorkUnitStatus.PAUSED,
    "BLOCKED": WorkUnitStatus.PENDING,
    "SUPERSEDED": WorkUnitStatus.CANCELLED,
}

TERMINAL_WORK_UNIT_STATUSES: Final[frozenset[WorkUnitStatus]] = frozenset(
    {
        WorkUnitStatus.COMPLETED,
        WorkUnitStatus.SKIPPED,
        WorkUnitStatus.CANCELLED,
    }
)

SATISFIED_DEPENDENCY_STATUSES: Final[frozenset[WorkUnitStatus]] = frozenset(
    {
        WorkUnitStatus.COMPLETED,
        WorkUnitStatus.SKIPPED,
    }
)

FAILED_DEPENDENCY_STATUSES: Final[frozenset[WorkUnitStatus]] = frozenset(
    {
        WorkUnitStatus.ESCALATED,
        WorkUnitStatus.FAILED,
        WorkUnitStatus.CANCELLED,
    }
)

VALID_WORK_UNIT_TRANSITIONS: Final[dict[WorkUnitStatus, frozenset[WorkUnitStatus]]] = {
    WorkUnitStatus.PENDING: frozenset(
        {
            WorkUnitStatus.PENDING,
            WorkUnitStatus.RUNNING,
            WorkUnitStatus.PAUSED,
            WorkUnitStatus.COMPLETED,
            WorkUnitStatus.SKIPPED,
            WorkUnitStatus.FAILED,
            WorkUnitStatus.CANCELLED,
        }
    ),
    WorkUnitStatus.RUNNING: frozenset(
        {
            WorkUnitStatus.RUNNING,
            WorkUnitStatus.COMPLETED,
            WorkUnitStatus.PAUSED,
            WorkUnitStatus.ESCALATED,
            WorkUnitStatus.FAILED,
            WorkUnitStatus.CANCELLED,
        }
    ),
    WorkUnitStatus.PAUSED: frozenset(
        {
            WorkUnitStatus.PAUSED,
            WorkUnitStatus.PENDING,
            WorkUnitStatus.RUNNING,
            WorkUnitStatus.COMPLETED,
            WorkUnitStatus.SKIPPED,
            WorkUnitStatus.FAILED,
            WorkUnitStatus.CANCELLED,
        }
    ),
    WorkUnitStatus.ESCALATED: frozenset(
        {
            WorkUnitStatus.ESCALATED,
            WorkUnitStatus.PENDING,
            WorkUnitStatus.RUNNING,
            WorkUnitStatus.COMPLETED,
            WorkUnitStatus.SKIPPED,
            WorkUnitStatus.FAILED,
            WorkUnitStatus.CANCELLED,
        }
    ),
    WorkUnitStatus.FAILED: frozenset(
        {
            WorkUnitStatus.FAILED,
            WorkUnitStatus.PENDING,
            WorkUnitStatus.RUNNING,
            WorkUnitStatus.COMPLETED,
            WorkUnitStatus.SKIPPED,
            WorkUnitStatus.CANCELLED,
        }
    ),
    WorkUnitStatus.COMPLETED: frozenset(
        {
            WorkUnitStatus.COMPLETED,
            WorkUnitStatus.PENDING,  # Explicit re-run / retry from start if requested
        }
    ),
    WorkUnitStatus.SKIPPED: frozenset(
        {
            WorkUnitStatus.SKIPPED,
            WorkUnitStatus.PENDING,
            WorkUnitStatus.COMPLETED,
        }
    ),
    WorkUnitStatus.CANCELLED: frozenset(
        {
            WorkUnitStatus.CANCELLED,
            WorkUnitStatus.PENDING,
        }
    ),
}


def normalize_work_unit_status(raw: WorkUnitStatus | str) -> WorkUnitStatus:
    """Normalize canonical or legacy persisted WorkUnit status strings."""
    if isinstance(raw, WorkUnitStatus):
        return raw
    token = str(raw or "").strip().upper()
    if not token:
        return WorkUnitStatus.PENDING
    mapped = _LEGACY_WU_STATUS_MAP.get(token)
    if mapped is not None:
        return mapped
    try:
        return WorkUnitStatus(token)
    except ValueError as exc:
        raise ValueError(f"Unknown WorkUnit status '{raw}'") from exc


def can_transition_work_unit(
    current: WorkUnitStatus | str, target: WorkUnitStatus | str
) -> bool:
    cur = normalize_work_unit_status(current)
    tgt = normalize_work_unit_status(target)
    return tgt in VALID_WORK_UNIT_TRANSITIONS.get(cur, frozenset())


def validate_work_unit_transition(
    work_unit_id: str,
    current: WorkUnitStatus | str,
    target: WorkUnitStatus | str,
) -> WorkUnitStatus:
    cur = normalize_work_unit_status(current)
    tgt = normalize_work_unit_status(target)
    if tgt not in VALID_WORK_UNIT_TRANSITIONS.get(cur, frozenset()):
        raise StateTransitionError("WorkUnit", work_unit_id, cur.value, tgt.value)
    return tgt


def work_unit_lookup_key(wu: WorkUnit) -> str:
    """Stable identifier used by depends_on edges (key if present, else id)."""
    return (wu.key or "").strip() or wu.id


@dataclass(frozen=True, slots=True)
class WorkUnitDependencyState:
    readiness: WorkUnitReadiness
    unmet_deps: tuple[str, ...] = ()
    blocking_deps: tuple[str, ...] = ()


def compute_work_unit_readiness(
    wu: WorkUnit,
    all_units: Sequence[WorkUnit],
) -> WorkUnitDependencyState:
    """Purely derive a WorkUnit's scheduling readiness from its status and depends_on."""
    status = normalize_work_unit_status(wu.status)
    if status in TERMINAL_WORK_UNIT_STATUSES:
        return WorkUnitDependencyState(readiness=WorkUnitReadiness.TERMINAL)
    if status == WorkUnitStatus.RUNNING:
        return WorkUnitDependencyState(readiness=WorkUnitReadiness.ACTIVE)
    if status in {WorkUnitStatus.ESCALATED, WorkUnitStatus.FAILED}:
        return WorkUnitDependencyState(readiness=WorkUnitReadiness.ESCALATED)

    # PENDING or PAUSED: check dependencies dynamically.
    by_ref: dict[str, WorkUnit] = {}
    for other in all_units:
        by_ref[other.id] = other
        if other.key:
            by_ref[other.key] = other

    unmet: list[str] = []
    blocking: list[str] = []
    for dep_ref in wu.depends_on:
        dep = by_ref.get(dep_ref)
        if dep is None:
            # Missing/deleted dependency shouldn't trap the unit forever; treat as unmet only if unresolved
            continue
        dep_status = normalize_work_unit_status(dep.status)
        if dep_status in SATISFIED_DEPENDENCY_STATUSES:
            continue
        label = work_unit_lookup_key(dep)
        unmet.append(label)
        if dep_status in FAILED_DEPENDENCY_STATUSES:
            blocking.append(label)

    if blocking:
        return WorkUnitDependencyState(
            readiness=WorkUnitReadiness.BLOCKED_BY_UPSTREAM,
            unmet_deps=tuple(unmet),
            blocking_deps=tuple(blocking),
        )
    if unmet:
        return WorkUnitDependencyState(
            readiness=WorkUnitReadiness.WAITING_ON_DEPS,
            unmet_deps=tuple(unmet),
        )
    return WorkUnitDependencyState(readiness=WorkUnitReadiness.RUNNABLE)


def normalize_scope_pattern(pattern: str) -> str:
    cleaned = str(pattern or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def file_scopes_overlap(scopes_a: Sequence[str], scopes_b: Sequence[str]) -> bool:
    """Return True if two file scope lists could concurrently write the same files."""
    norm_a = [normalize_scope_pattern(s) for s in scopes_a if normalize_scope_pattern(s)]
    norm_b = [normalize_scope_pattern(s) for s in scopes_b if normalize_scope_pattern(s)]
    if not norm_a or not norm_b:
        return False

    def _prefix(p: str) -> str:
        for ch in ("*", "?", "["):
            idx = p.find(ch)
            if idx != -1:
                p = p[:idx]
        return p.rstrip("/")

    for a in norm_a:
        pa = _prefix(a)
        for b in norm_b:
            pb = _prefix(b)
            if not pa or not pb:
                return True
            if pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                return True
    return False


def validate_work_unit_dag(units: Sequence[WorkUnit]) -> list[str]:
    """Validate a WorkUnit DAG (unique keys, valid deps, acyclicity, scope safety)."""
    errors: list[str] = []
    if not units:
        return ["DAG must contain at least one WorkUnit."]

    by_key: dict[str, WorkUnit] = {}
    for idx, wu in enumerate(units):
        key = work_unit_lookup_key(wu)
        if not key:
            errors.append(f"WorkUnit[{idx}] is missing a non-empty key/id.")
            continue
        if key in by_key:
            errors.append(f"Duplicate WorkUnit key '{key}'.")
            continue
        by_key[key] = wu
        if not (wu.domain or "").strip():
            errors.append(f"WorkUnit '{key}' is missing required 'domain'.")

    for key, wu in by_key.items():
        for dep in wu.depends_on:
            if dep == key:
                errors.append(f"WorkUnit '{key}' cannot depend on itself.")
            elif dep not in by_key:
                errors.append(f"WorkUnit '{key}' depends on unknown WorkUnit '{dep}'.")

    if errors:
        return errors

    # Kahn's topological cycle check
    in_degree: dict[str, int] = dict.fromkeys(by_key, 0)
    dependents: dict[str, list[str]] = {k: [] for k in by_key}
    for key, wu in by_key.items():
        for dep in wu.depends_on:
            in_degree[key] += 1
            dependents[dep].append(key)

    queue: deque[str] = deque(k for k, deg in in_degree.items() if deg == 0)
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited != len(by_key):
        cycle_nodes = sorted(k for k, deg in in_degree.items() if deg > 0)
        errors.append(
            f"DAG contains a dependency cycle involving: {', '.join(cycle_nodes)}."
        )
        return errors

    # Reachability check for parallel scope conflicts
    ancestors: dict[str, set[str]] = {k: set() for k in by_key}
    order: list[str] = []
    deg_copy = dict(in_degree)
    for k, wu in by_key.items():
        deg_copy[k] = len(wu.depends_on)
    q2: deque[str] = deque(k for k, d in deg_copy.items() if d == 0)
    while q2:
        cur = q2.popleft()
        order.append(cur)
        for nxt in dependents[cur]:
            ancestors[nxt].add(cur)
            ancestors[nxt].update(ancestors[cur])
            deg_copy[nxt] -= 1
            if deg_copy[nxt] == 0:
                q2.append(nxt)

    keys = list(order)
    for i in range(len(keys)):
        ka = keys[i]
        wa = by_key[ka]
        for j in range(i + 1, len(keys)):
            kb = keys[j]
            wb = by_key[kb]
            if ka in ancestors[kb] or kb in ancestors[ka]:
                continue
            # Parallel sibling WorkUnits in the same repo must not write overlapping files.
            if (wa.domain or "").strip() != (wb.domain or "").strip():
                continue
            if wa.file_scopes and wb.file_scopes:
                if file_scopes_overlap(wa.file_scopes, wb.file_scopes):
                    errors.append(
                        f"Parallel WorkUnits '{ka}' and '{kb}' have overlapping file_scopes "
                        f"in domain '{wa.domain}'; add a depends_on edge or narrow file_scopes."
                    )
            else:
                ta = (wa.target or "").strip()
                tb = (wb.target or "").strip()
                if not ta or not tb or ta == tb:
                    errors.append(
                        f"Parallel WorkUnits '{ka}' and '{kb}' target the same scope in domain "
                        f"'{wa.domain}' without disjoint file_scopes; add a depends_on edge."
                    )

    return errors
