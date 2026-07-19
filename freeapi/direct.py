from __future__ import annotations


class DirectUnavailable(Exception):
    """No reusable in-memory credentials are available yet."""


class DirectAuthExpired(Exception):
    """The provider rejected credentials before accepting the message."""


class DirectProtocolRequired(Exception):
    """The provider requires browser-generated signing or request metadata."""

