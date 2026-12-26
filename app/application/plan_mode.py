"""Plan Mode approval, Q&A classification, and interaction question helpers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from app.domain.models import DEFAULT_PLAN_APPROVE_CHOICE

PLAN_QA_PREFIX = "[PLAN Q&A"
PLAN_QA_INSTRUCTION_PREFIX = (
    "[PLAN Q&A — The user is asking a follow-up question about the current plan in chat. "
    "Answer concisely in chat. Do NOT modify the plan, do NOT dispatch WorkUnits, "
    "and do NOT approve the plan. Keep the existing plan active for review.]\n\n"
)

_PLAN_OPTION_PREFIX_RE = re.compile(
    r"^(?:\(\s*recommended\s*\)\s*|\[recommended\]\s*)+", re.IGNORECASE
)


def is_explicit_plan_approval(text: str) -> bool:
    """Return True if the user response explicitly approves the proposed plan."""
    norm = " ".join((text or "").strip().lower().split())
    norm = _PLAN_OPTION_PREFIX_RE.sub("", norm).strip()
    if not norm or "revise" in norm or norm.startswith(PLAN_QA_PREFIX.lower()):
        return False
    if norm.startswith("approve"):
        return True
    return norm in {"yes", "lgtm", "proceed", "go ahead", "looks good"}


def is_plan_approval_questions(questions: Sequence[dict[str, Any]]) -> bool:
    """Return True if a structured ask_question payload represents a plan approval prompt."""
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


def build_plan_approval_prompt() -> tuple[str, list[dict[str, Any]]]:
    """Return canonical plan approval prompt text and structured question payload."""
    plan_q_text = (
        "Review the proposed plan above. Approve to start implementation, "
        "or reply with requested changes."
    )
    plan_questions = [
        {
            "question": plan_q_text,
            "options": [
                {"id": "approve", "text": DEFAULT_PLAN_APPROVE_CHOICE},
                {"id": "revise", "text": "Revise plan"},
            ],
            "is_multi_select": False,
        }
    ]
    return plan_q_text, plan_questions


# Backward-compatible private aliases
_is_explicit_plan_approval = is_explicit_plan_approval
_is_plan_approval_questions = is_plan_approval_questions
