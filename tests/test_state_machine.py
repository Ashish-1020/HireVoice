from __future__ import annotations

import pytest

from app.agents.state_machine import TERMINAL_STATES, TRANSITIONS, can_transition, path_to, validate_transition
from app.core.errors import InvalidStateTransition
from app.models.enums import ConversationState as S


def test_every_state_has_rules() -> None:
    assert set(TRANSITIONS) == set(S)


@pytest.mark.parametrize("a,b", [
    (S.INITIALIZING, S.CALLING), (S.CALLING, S.CONNECTED), (S.CONNECTED, S.INTRODUCTION),
    (S.INTRODUCTION, S.CONSENT_CONFIRMATION), (S.CONSENT_CONFIRMATION, S.JOB_EXPLANATION),
    (S.JOB_EXPLANATION, S.SCREENING), (S.SCREENING, S.AVAILABILITY_COLLECTION),
    (S.AVAILABILITY_COLLECTION, S.SLOT_SELECTION), (S.SLOT_SELECTION, S.BOOKING_CONFIRMATION),
    (S.BOOKING_CONFIRMATION, S.COMPLETED), (S.SCREENING, S.CALLBACK_REQUESTED), (S.INTRODUCTION, S.OPTED_OUT),
    (S.SLOT_SELECTION, S.AVAILABILITY_COLLECTION), (S.CALLING, S.FAILED),
])
def test_valid_transitions(a: S, b: S) -> None:
    validate_transition(a, b)


@pytest.mark.parametrize("a,b", [
    (S.CALLING, S.SCREENING),             # can't skip connection/consent
    (S.INTRODUCTION, S.SCREENING),        # can't screen before consent
    (S.CONSENT_CONFIRMATION, S.SLOT_SELECTION),
    (S.SCREENING, S.BOOKING_CONFIRMATION),  # can't book without offering slots
    (S.BOOKING_CONFIRMATION, S.SCREENING),  # no going back
    (S.CONNECTED, S.COMPLETED),
])
def test_invalid_transitions(a: S, b: S) -> None:
    with pytest.raises(InvalidStateTransition):
        validate_transition(a, b)


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATES))
def test_terminal_states_are_final(terminal: S) -> None:
    for other in S:
        if other != terminal:
            assert not can_transition(terminal, other)
    validate_transition(terminal, terminal)  # idempotent no-op is fine


def test_path_to_walks_forward_without_exits() -> None:
    assert path_to(S.INITIALIZING, S.INTRODUCTION) == [S.CONNECTED, S.INTRODUCTION]
    assert path_to(S.INTRODUCTION, S.JOB_EXPLANATION) == [S.CONSENT_CONFIRMATION, S.JOB_EXPLANATION]
    assert path_to(S.SCREENING, S.CALLBACK_REQUESTED) == [S.CALLBACK_REQUESTED]
    with pytest.raises(InvalidStateTransition):
        path_to(S.COMPLETED, S.SCREENING)
    with pytest.raises(InvalidStateTransition):
        path_to(S.BOOKING_CONFIRMATION, S.SCREENING)
