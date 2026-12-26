"""Class exception."""

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import math
from typing import Any


class EnedisException(Exception):
    """Enedis exception.

    ``detail`` carries the error description (``str(error)`` returns it) and
    ``status`` the HTTP status code of the failed call, when there was one, so
    e.g. a server error is identifiable with ``error.status >= 500``.
    """

    def __init__(
        self, detail: Any = None, *args: Any, status: int | None = None
    ) -> None:
        """Init.

        The legacy ``Exception(status, detail)`` two-argument form is still
        accepted: an ``int`` first argument followed by a detail is read as the
        status code.
        """
        if detail is None and not args:
            super().__init__()
        else:
            super().__init__(detail, *args)
        if args and isinstance(detail, int) and status is None:
            status, detail = detail, args[0]
        self.detail = detail
        self.status = status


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
    until the quota resets. ``retry_at`` and ``retry_after`` expose it parsed.
    """

    def __init__(
        self,
        detail: Any = None,
        next_access_time: str | None = None,
        *,
        status: int | None = None,
    ) -> None:
        """Init."""
        super().__init__(detail, status=status)
        self.next_access_time = next_access_time
        self.created_at = datetime.now(UTC)

    @property
    def retry_at(self) -> datetime | None:
        """Return when the request may be retried (aware UTC), if known.

        ``next_access_time`` may be an ISO 8601 datetime (naive values are
        UTC), a number of seconds counted from the creation of the error
        (``Retry-After`` delta) or an HTTP-date.
        """
        value = self.next_access_time
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            seconds = float(text)
        except ValueError:
            pass
        else:
            if not math.isfinite(seconds):
                return None
            try:
                return self.created_at + timedelta(seconds=max(seconds, 0.0))
            except OverflowError:
                return None
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            try:
                when = parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
        if when.tzinfo is None:
            return when.replace(tzinfo=UTC)
        try:
            return when.astimezone(UTC)
        except OverflowError:
            return None

    @property
    def retry_after(self) -> float | None:
        """Return the seconds left before the request may be retried (>= 0)."""
        if (when := self.retry_at) is None:
            return None
        return max((when - datetime.now(UTC)).total_seconds(), 0.0)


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
