"""Session (Task) lifecycle state machine — strictly separated from WorkUnit execution."""

from __future__ import annotations

from typing import Final

from app.domain.models import TaskStatus


class StateTransitionError(ValueError):
    """Raised when an illegal Session or WorkUnit state transition is attempted."""

    def __init__(self, entity: str, entity_id: str, current: str, target: str) -> None:
        super().__init__(
            f"Illegal {entity} transition for '{entity_id}': {current} -> {target}"
        )
        self.entity = entity
        self.entity_id = entity_id
        self.current = current
        self.target = target


# Legal Session (Task) transitions.
# Note: TaskStatus.BLOCKED is a deprecated legacy status normalized to WAITING_FOR_INPUT;
# it is never a legal transition target for new transitions.
VALID_SESSION_TRANSITIONS: Final[dict[TaskStatus, frozenset[TaskStatus]]] = {
    TaskStatus.QUEUED: frozenset(
        {
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.PAUSED,
            TaskStatus.PAUSED_BUDGET,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.RUNNING,
            TaskStatus.IDLE,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.PAUSED,
            TaskStatus.PAUSED_BUDGET,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.IDLE: frozenset(
        {
            TaskStatus.IDLE,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.PAUSED,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.WAITING_FOR_INPUT: frozenset(
        {
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.IDLE,
            TaskStatus.PAUSED,
            TaskStatus.PAUSED_BUDGET,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.PAUSED: frozenset(
        {
            TaskStatus.PAUSED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.PAUSED_BUDGET: frozenset(
        {
            TaskStatus.PAUSED_BUDGET,
            TaskStatus.PAUSED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.READY_FOR_REVIEW: frozenset(
        {
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.PAUSED,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    # Legacy rows loaded from older DBs can transition out of BLOCKED cleanly.
    TaskStatus.BLOCKED: frozenset(
        {
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.PAUSED,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.COMPLETED: frozenset(
        {
            TaskStatus.COMPLETED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.FAILED: frozenset(
        {
            TaskStatus.FAILED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.WAITING_FOR_INPUT,
            TaskStatus.PAUSED,
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.COMPLETED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.CANCELLED: frozenset(
        {
            TaskStatus.CANCELLED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.PAUSED,
        }
    ),
}


def normalize_session_status(raw: TaskStatus | str) -> TaskStatus:
    """Normalize persisted/legacy session status values into canonical TaskStatus."""
    if isinstance(raw, TaskStatus):
        status = raw
    else:
        token = str(raw or "").strip().upper()
        try:
            status = TaskStatus(token)
        except ValueError as exc:
            raise ValueError(f"Unknown session status '{raw}'") from exc
    if status == TaskStatus.BLOCKED:
        return TaskStatus.WAITING_FOR_INPUT
    return status


def can_transition_session(current: TaskStatus | str, target: TaskStatus | str) -> bool:
    """Return True if transitioning a session from current -> target is legal."""
    cur = current if isinstance(current, TaskStatus) else TaskStatus(str(current).strip().upper())
    tgt = target if isinstance(target, TaskStatus) else TaskStatus(str(target).strip().upper())
    allowed = VALID_SESSION_TRANSITIONS.get(cur, frozenset())
    return tgt in allowed


def validate_session_transition(
    task_id: str,
    current: TaskStatus | str,
    target: TaskStatus | str,
) -> TaskStatus:
    """Validate and return target TaskStatus, raising StateTransitionError if illegal."""
    cur = current if isinstance(current, TaskStatus) else TaskStatus(str(current).strip().upper())
    tgt = target if isinstance(target, TaskStatus) else TaskStatus(str(target).strip().upper())
    if tgt == TaskStatus.BLOCKED:
        raise StateTransitionError("Session", task_id, cur.value, tgt.value)
    if not can_transition_session(cur, tgt):
        raise StateTransitionError("Session", task_id, cur.value, tgt.value)
    return tgt
