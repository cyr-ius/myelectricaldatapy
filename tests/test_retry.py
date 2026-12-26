"""Tests for the exception attributes and the automatic retries of EnedisAuth."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError
from freezegun import freeze_time
import pytest

from myelectricaldatapy import (
    AuthenticationError,
    EnedisException,
    LimitReached,
    ThrottlingError,
)
from myelectricaldatapy.auth import EnedisAuth
from myelectricaldatapy.exceptions import HttpRequestError, TimeoutExceededError

from .consts import CLIENT_ID, CLIENT_SECRET
from .test_auth import TOKEN_PAYLOAD, _response, _session

OK = {"success": True, "data": "ok"}


@pytest.fixture
def sleep() -> Iterator[AsyncMock]:
    """Patch the retry wait so tests are instant."""
    with patch("myelectricaldatapy.auth._sleep", new=AsyncMock()) as mock:
        yield mock


def _auth(session: MagicMock, **kwargs: Any) -> EnedisAuth:
    return EnedisAuth(session, CLIENT_ID, CLIENT_SECRET, **kwargs)


# --- exceptions -------------------------------------------------------------


def test_exception_detail_and_status() -> None:
    """``str`` stays the detail; ``detail`` and ``status`` are exposed."""
    error = EnedisException("x", status=503)
    assert str(error) == "x"
    assert error.detail == "x"
    assert error.status == 503
    assert EnedisException("x").status is None
    assert str(EnedisException()) == ""
    assert str(AuthenticationError("bad")) == "bad"


def test_exception_legacy_two_arguments() -> None:
    """The legacy ``Exception(status, detail)`` form maps to status/detail."""
    error = LimitReached(409, {"detail": "Limit reached"})
    assert error.status == 409
    assert error.detail == {"detail": "Limit reached"}
    assert error.partial_data is None


@freeze_time("2026-12-12 14:00:00")
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-12T15:00:00Z", datetime(2026, 12, 12, 15, tzinfo=UTC)),
        ("2026-12-12T16:00:00+01:00", datetime(2026, 12, 12, 15, tzinfo=UTC)),
        ("2026-12-12T15:00:00", datetime(2026, 12, 12, 15, tzinfo=UTC)),
        ("120", datetime(2026, 12, 12, 14, 2, tzinfo=UTC)),
        ("1.5", datetime(2026, 12, 12, 14, 0, 1, 500000, tzinfo=UTC)),
        ("Sat, 12 Dec 2026 15:00:00 GMT", datetime(2026, 12, 12, 15, tzinfo=UTC)),
        ("garbage", None),
        ("", None),
        ("nan", None),
        (None, None),
    ],
)
def test_retry_at(value: str | None, expected: datetime | None) -> None:
    """``retry_at`` parses ISO 8601, seconds and HTTP-dates."""
    error = ThrottlingError("Throttled", next_access_time=value)
    assert error.next_access_time == value
    assert error.retry_at == expected
    if expected is not None:
        assert error.retry_at.tzinfo is not None


def test_retry_after_counts_from_creation() -> None:
    """A delta is relative to the creation of the error; never negative."""
    with freeze_time("2026-12-12 14:00:00") as frozen:
        error = ThrottlingError("Throttled", next_access_time="120")
        assert error.retry_after == 120
        frozen.tick(timedelta(seconds=30))
        assert error.retry_after == 90
        frozen.tick(timedelta(seconds=300))
        assert error.retry_after == 0
        assert ThrottlingError("Throttled").retry_after is None


# --- status propagation -----------------------------------------------------


@pytest.mark.parametrize(
    ("status", "exception"),
    [
        (401, AuthenticationError),
        (403, AuthenticationError),
        (409, LimitReached),
        (429, ThrottlingError),
        (404, EnedisException),
        (503, EnedisException),
    ],
)
async def test_status_propagation(status: int, exception: type) -> None:
    """Errors raised from an HTTP failure carry its status."""
    auth = _auth(_session(_response({"detail": "boom"}, status)))
    with pytest.raises(exception) as excinfo:
        await auth.async_get_token()
    assert excinfo.value.status == status
    assert excinfo.value.detail == "boom"


# --- retries ----------------------------------------------------------------


@freeze_time("2026-12-12 14:00:00")
async def test_retry_on_429_with_retry_after(sleep: AsyncMock) -> None:
    """A 429 is retried after its ``Retry-After``."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"detail": "Too many"}, 429, {"Retry-After": "5"}),
        _response(OK),
    )
    assert await _auth(session, max_retries=2).async_request("/pdl") == "ok"
    sleep.assert_awaited_once_with(5.0)


async def test_retry_on_429_without_retry_after(sleep: AsyncMock) -> None:
    """A 429 without ``Retry-After`` uses exponential backoff."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"detail": "Too many"}, 429),
        _response({"detail": "Too many"}, 429),
        _response(OK),
    )
    assert await _auth(session, max_retries=3).async_request("/pdl") == "ok"
    assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]


async def test_retry_on_503(sleep: AsyncMock) -> None:
    """A server error is retried with exponential backoff."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"detail": "Unavailable"}, 503),
        _response({"detail": "Unavailable"}, 502),
        _response(OK),
    )
    assert await _auth(session, max_retries=3).async_request("/pdl") == "ok"
    assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]


async def test_backoff_capped_by_max_wait(sleep: AsyncMock) -> None:
    """The backoff never exceeds ``max_wait``."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        *[_response({"detail": "Unavailable"}, 500) for _ in range(4)],
        _response(OK),
    )
    auth = _auth(session, max_retries=5, max_wait=3)
    assert await auth.async_request("/pdl") == "ok"
    assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0, 3.0, 3.0]


async def test_retry_on_network_error(sleep: AsyncMock) -> None:
    """Network errors and timeouts are retried."""
    session = MagicMock()
    session.request = AsyncMock(
        side_effect=[
            _response(TOKEN_PAYLOAD),
            ClientConnectionError("down"),
            TimeoutError(),
            _response(OK),
        ]
    )
    assert await _auth(session, max_retries=2).async_request("/pdl") == "ok"
    assert sleep.await_count == 2


async def test_no_retry_by_default(sleep: AsyncMock) -> None:
    """``max_retries=0`` keeps the historical behaviour."""
    session = _session(
        _response(TOKEN_PAYLOAD), _response({"detail": "Unavailable"}, 503)
    )
    with pytest.raises(EnedisException) as excinfo:
        await _auth(session).async_request("/pdl")
    assert excinfo.value.status == 503
    sleep.assert_not_awaited()


async def test_no_retry_on_daily_quota(sleep: AsyncMock) -> None:
    """A quota refusal without ``retry_at`` is raised at once."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response(
            {
                "success": False,
                "error": {"code": "RATE_LIMIT_EXCEEDED", "message": "Daily quota"},
            }
        ),
    )
    with pytest.raises(ThrottlingError, match="Daily quota"):
        await _auth(session, max_retries=3).async_request("/pdl")
    sleep.assert_not_awaited()


@freeze_time("2026-12-12 14:00:00")
async def test_retry_after_beyond_max_wait(sleep: AsyncMock) -> None:
    """A throttling asking to wait longer than ``max_wait`` is raised at once."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response(
            {
                "success": False,
                "error": {
                    "code": "ENEDIS_RATE_LIMITED",
                    "message": "Quota Enedis",
                    "retry_at": "2026-12-12T15:00:00Z",
                },
            }
        ),
    )
    with pytest.raises(ThrottlingError):
        await _auth(session, max_retries=3).async_request("/pdl")
    sleep.assert_not_awaited()


@freeze_time("2026-12-12 14:00:00")
async def test_retry_at_in_body_within_max_wait(sleep: AsyncMock) -> None:
    """A short ``retry_at`` in a 200 body is waited for, with a 1s floor."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response(
            {
                "success": False,
                "error": {
                    "code": "ENEDIS_RATE_LIMITED",
                    "message": "Quota Enedis",
                    "retry_at": "2026-12-12T14:00:00Z",
                },
            }
        ),
        _response(OK),
    )
    assert await _auth(session, max_retries=1).async_request("/pdl") == "ok"
    sleep.assert_awaited_once_with(1.0)


async def test_give_up_after_max_retries(sleep: AsyncMock) -> None:
    """The last error is raised once the retries are exhausted."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"detail": "first"}, 503),
        _response({"detail": "second"}, 500),
        _response({"detail": "last"}, 502),
    )
    with pytest.raises(EnedisException, match="last") as excinfo:
        await _auth(session, max_retries=2).async_request("/pdl")
    assert excinfo.value.status == 502
    assert sleep.await_count == 2


@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_no_retry_on_client_errors(sleep: AsyncMock, status: int) -> None:
    """Client errors (and 409 limits) are never retried."""
    session = _session(_response(TOKEN_PAYLOAD), _response({"detail": "no"}, status))
    with pytest.raises(EnedisException):
        await _auth(session, max_retries=3).async_request("/pdl")
    sleep.assert_not_awaited()


async def test_no_retry_on_authentication_error(sleep: AsyncMock) -> None:
    """Rejected credentials are not retried beyond the token renewal."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"detail": "denied"}, 401),
        _response({**TOKEN_PAYLOAD, "access_token": "jwt-2"}),
        _response({"detail": "denied"}, 401),
    )
    with pytest.raises(AuthenticationError):
        await _auth(session, max_retries=3).async_request("/pdl")
    assert session.request.await_count == 4
    sleep.assert_not_awaited()


async def test_cancellation_propagates(sleep: AsyncMock) -> None:
    """A cancellation is neither mapped to a timeout nor retried."""
    session = MagicMock()
    session.request = AsyncMock(
        side_effect=[_response(TOKEN_PAYLOAD), asyncio.CancelledError()]
    )
    with pytest.raises(asyncio.CancelledError):
        await _auth(session, max_retries=3).async_request("/pdl")
    sleep.assert_not_awaited()


async def test_timeout_maps_to_timeout_exceeded() -> None:
    """A timeout is still reported as :class:`TimeoutExceededError`."""
    session = MagicMock()
    session.request = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutExceededError):
        await _auth(session).async_get_token()


async def test_network_error_maps_to_http_request_error() -> None:
    """A network error is still reported as :class:`HttpRequestError`."""
    session = MagicMock()
    session.request = AsyncMock(side_effect=ClientConnectionError("down"))
    with pytest.raises(HttpRequestError):
        await _auth(session).async_get_token()


async def test_out_of_range_delays_are_ignored() -> None:
    """Absurd expiry and retry values never raise an OverflowError."""
    assert ThrottlingError("x", "1e300").retry_after is None
    assert ThrottlingError("x", "0001-01-01T00:00:00+05:00").retry_after is None

    claims = base64.urlsafe_b64encode(json.dumps({"exp": 10**30}).encode()).decode()
    payload = {"access_token": f"h.{claims}.s", "expires_in": 10**30}
    auth = _auth(_session(_response(payload)))
    await auth.async_get_token()
    assert auth.token_is_valid


async def test_retry_log_masks_the_pdl(
    sleep: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The usage point id is not written in full in the logs."""
    auth = _auth(
        _session(_response(TOKEN_PAYLOAD), _response({}, 503), _response(OK)),
        max_retries=1,
    )
    await auth.async_request("/enedis/address/01234567890123")
    assert "/enedis/address/***0123" in caplog.text
    assert "01234567890123" not in caplog.text
