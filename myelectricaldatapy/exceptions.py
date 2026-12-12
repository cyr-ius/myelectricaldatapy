"""Class exception."""

from typing import Any


class EnedisException(Exception):
    """Enedis exception."""


class LimitReached(EnedisException):
    """Limit reached exception.

    ``partial_data`` optionally carries whatever a paginated fetch (e.g.
    ``Enedis._async_get_details``) already collected before hitting the
    limit, so callers can persist that progress instead of discarding it.
    """

    partial_data: Any = None


class ThrottlingError(LimitReached):
    """Raised when MyElectricalData throttles the request.

    The gateway answers either with HTTP 429 or with an HTTP 200 status and a
    body such as::

        {"success": false,
         "error": {"code": "ENEDIS_RATE_LIMITED", "message": "...",
                   "retry_at": "2026-12-12T15:00:00Z"}}

    ``next_access_time`` carries the raw ``retry_at`` value (or the
    ``Retry-After`` header of a 429) when provided, so callers can back off
    until the quota resets.
    """

    def __init__(self, detail: Any, next_access_time: str | None = None) -> None:
        """Init."""
        super().__init__(detail)
        self.next_access_time = next_access_time


class AuthenticationError(EnedisException):
    """Raised when the client credentials or the access token are rejected."""


class TimeoutExceededError(EnedisException):
    """Timeout exceeded exception."""


class HttpRequestError(EnedisException):
    """Http request error."""


class PayloadError(EnedisException):
    """Raised when an API payload cannot be decoded or does not match the schema."""


class AnalyticsError(EnedisException):
    """Raised when analytics computation fails on the provided dataset."""
