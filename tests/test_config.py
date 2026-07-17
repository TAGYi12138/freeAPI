from __future__ import annotations

from datetime import datetime

import pytest

from freeapi.config import account_alias_from_username, validate_account_alias


def test_account_alias_uses_supplied_username_or_email_local_part() -> None:
    assert account_alias_from_username("Octocat", []) == "Octocat"
    assert account_alias_from_username("octocat@example.com", []) == "octocat"


def test_duplicate_username_gets_readable_time_suffix() -> None:
    now = datetime(2026, 7, 17, 12, 34, 56)
    first_duplicate = account_alias_from_username(
        "octocat", ["octocat"], now=now
    )
    second_duplicate = account_alias_from_username(
        "octocat", ["octocat", first_duplicate], now=now
    )

    assert first_duplicate == "octocat-20260717-123456"
    assert second_duplicate == "octocat-20260717-123456-2"


def test_account_alias_requires_a_usable_username() -> None:
    with pytest.raises(ValueError, match="username is required"):
        account_alias_from_username("@@@", [])


def test_account_alias_supports_full_github_username_plus_timestamp() -> None:
    username = "a" * 39
    duplicate = account_alias_from_username(
        username, [username], now=datetime(2026, 7, 17, 12, 34, 56)
    )
    assert len(duplicate) <= 64
    assert duplicate.startswith(username)
    assert validate_account_alias(duplicate) == duplicate
