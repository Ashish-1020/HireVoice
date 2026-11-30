"""Deterministic conversation workflow.

The LLM never sets the state directly. Tools ask for a transition and this
module decides whether it is legal; persistence (with a row lock) lives in
``app.services.call_service.transition_call_state``.
"""

from __future__ import annotations

from app.core.errors import InvalidStateTransition
from app.models.enums import ConversationState as S

TERMINAL_STATES: frozenset[S] = frozenset({S.COMPLETED, S.CALLBACK_REQUESTED, S.OPTED_OUT, S.FAILED})

# States in which the candidate is on the line and talking to the agent.
LIVE_STATES: frozenset[S] = frozenset({
    S.INTRODUCTION, S.CONSENT_CONFIRMATION, S.JOB_EXPLANATION, S.SCREENING,
    S.AVAILABILITY_COLLECTION, S.SLOT_SELECTION, S.BOOKING_CONFIRMATION,
})

# Exits available from any live state.
_EXITS = {S.CALLBACK_REQUESTED, S.OPTED_OUT, S.COMPLETED, S.FAILED}

TRANSITIONS: dict[S, frozenset[S]] = {
    S.INITIALIZING: frozenset({S.CALLING, S.CONNECTED, S.FAILED}),  # CONNECTED: local simulation has no dialing
    S.CALLING: frozenset({S.CONNECTED, S.FAILED}),
    S.CONNECTED: frozenset({S.INTRODUCTION, S.FAILED}),
    S.INTRODUCTION: frozenset({S.CONSENT_CONFIRMATION} | _EXITS),
    S.CONSENT_CONFIRMATION: frozenset({S.JOB_EXPLANATION} | _EXITS),
    S.JOB_EXPLANATION: frozenset({S.SCREENING, S.AVAILABILITY_COLLECTION} | _EXITS),
    S.SCREENING: frozenset({S.AVAILABILITY_COLLECTION} | _EXITS),
    S.AVAILABILITY_COLLECTION: frozenset({S.SLOT_SELECTION} | _EXITS),
    S.SLOT_SELECTION: frozenset({S.BOOKING_CONFIRMATION, S.AVAILABILITY_COLLECTION} | _EXITS),
    S.BOOKING_CONFIRMATION: frozenset({S.COMPLETED, S.FAILED}),
    # Terminal states never change.
    S.COMPLETED: frozenset(),
    S.CALLBACK_REQUESTED: frozenset(),
    S.OPTED_OUT: frozenset(),
    S.FAILED: frozenset(),
}


def can_transition(current: S, target: S) -> bool:
    return target in TRANSITIONS[current]


def validate_transition(current: S, target: S) -> None:
    if current == target:
        return  # idempotent no-op
    if not can_transition(current, target):
        raise InvalidStateTransition(f"cannot move from {current.value} to {target.value}")


def is_terminal(state: S) -> bool:
    return state in TERMINAL_STATES


def path_to(current: S, target: S) -> list[S]:
    """Shortest legal path (BFS) from current to target, excluding current.

    Used for *forward-only* progress such as INTRODUCTION -> JOB_EXPLANATION
    after the candidate confirms identity and consent in a single answer.
    """
    if current == target:
        return []
    frontier: list[tuple[S, list[S]]] = [(current, [])]
    seen = {current}
    while frontier:
        state, path = frontier.pop(0)
        for nxt in TRANSITIONS[state]:
            if nxt in seen:
                continue
            if nxt == target:
                return [*path, nxt]
            # Never route through an exit state.
            if nxt in TERMINAL_STATES:
                continue
            seen.add(nxt)
            frontier.append((nxt, [*path, nxt]))
    raise InvalidStateTransition(f"no path from {current.value} to {target.value}")
