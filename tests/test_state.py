import pytest

from freeapi.state import (
    InvalidTransition,
    JobState,
    assert_transition,
    is_terminal,
)


def test_happy_path_transitions():
    pipeline = [
        JobState.QUEUED,
        JobState.PREPARING_BROWSER,
        JobState.CHECKING_PAGE,
        JobState.TYPING,
        JobState.SUBMITTED,
        JobState.WAITING_FOR_RESPONSE,
        JobState.STREAMING,
        JobState.COMPLETED,
    ]
    for current, target in zip(pipeline, pipeline[1:]):
        assert_transition(current, target)


def test_error_states_reachable_from_any_active_state():
    for current in [JobState.QUEUED, JobState.TYPING, JobState.STREAMING]:
        for target in [
            JobState.LOGIN_REQUIRED,
            JobState.HUMAN_ACTION_REQUIRED,
            JobState.RATE_LIMITED,
            JobState.SITE_CHANGED,
            JobState.TIMEOUT,
            JobState.CANCELLED,
            JobState.FAILED,
        ]:
            assert_transition(current, target)


def test_terminal_states_have_no_transitions():
    with pytest.raises(InvalidTransition):
        assert_transition(JobState.COMPLETED, JobState.QUEUED)
    with pytest.raises(InvalidTransition):
        assert_transition(JobState.FAILED, JobState.QUEUED)


def test_no_skipping_pipeline_stages():
    with pytest.raises(InvalidTransition):
        assert_transition(JobState.QUEUED, JobState.STREAMING)


def test_is_terminal():
    assert is_terminal(JobState.COMPLETED)
    assert is_terminal(JobState.CANCELLED)
    assert not is_terminal(JobState.STREAMING)
