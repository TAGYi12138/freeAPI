from __future__ import annotations

from enum import Enum


class JobState(str, Enum):
    QUEUED = "queued"
    PREPARING_BROWSER = "preparing_browser"
    CHECKING_PAGE = "checking_page"
    TYPING = "typing"
    SUBMITTED = "submitted"
    WAITING_FOR_RESPONSE = "waiting_for_response"
    STREAMING = "streaming"
    COMPLETED = "completed"
    LOGIN_REQUIRED = "login_required"
    HUMAN_ACTION_REQUIRED = "human_action_required"
    RATE_LIMITED = "rate_limited"
    SITE_CHANGED = "site_changed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL_STATES = frozenset(
    {
        JobState.COMPLETED,
        JobState.LOGIN_REQUIRED,
        JobState.HUMAN_ACTION_REQUIRED,
        JobState.RATE_LIMITED,
        JobState.SITE_CHANGED,
        JobState.TIMEOUT,
        JobState.CANCELLED,
        JobState.FAILED,
    }
)

ERROR_STATES = TERMINAL_STATES - {JobState.COMPLETED}

_PIPELINE = [
    JobState.QUEUED,
    JobState.PREPARING_BROWSER,
    JobState.CHECKING_PAGE,
    JobState.TYPING,
    JobState.SUBMITTED,
    JobState.WAITING_FOR_RESPONSE,
    JobState.STREAMING,
    JobState.COMPLETED,
]

_ALLOWED: dict[JobState, frozenset[JobState]] = {}
for i, state in enumerate(_PIPELINE[:-1]):
    _ALLOWED[state] = frozenset({_PIPELINE[i + 1]}) | ERROR_STATES
for state in TERMINAL_STATES:
    _ALLOWED[state] = frozenset()


class InvalidTransition(Exception):
    def __init__(self, current: JobState, target: JobState) -> None:
        super().__init__(f"invalid transition: {current.value} -> {target.value}")
        self.current = current
        self.target = target


def assert_transition(current: JobState, target: JobState) -> None:
    if target not in _ALLOWED.get(current, frozenset()):
        raise InvalidTransition(current, target)


def is_terminal(state: JobState) -> bool:
    return state in TERMINAL_STATES
