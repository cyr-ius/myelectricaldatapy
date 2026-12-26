"""Tests for the low-level MyElectricalData auth layer."""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientResponseError
from freezegun import freeze_time
import pytest

from myelectricaldatapy import (
    AuthenticationError,
    EnedisException,
    LimitReached,
    ThrottlingError,
)
from myelectricaldatapy.auth import URL, EnedisAuth

from .consts import CLIENT_ID, CLIENT_SECRET

TOKEN_PAYLOAD = {
    "access_token": "jwt-1",
    "token_type": "bearer",
    "expires_in": 2592000,
}


def _response(
    payload: Any, status: int = 200, headers: dict | None = None
) -> MagicMock:
    """Return a mocked aiohttp response carrying ``payload``."""
    body = json.dumps(payload).encode()
    response = MagicMock()
    response.status = status
    response.read = AsyncMock(return_value=body)
    response.headers = {"Content-Type": "application/json"}
    response.json = AsyncMock(return_value=payload)
    if status >= 400:
        response.raise_for_status = MagicMock(
            side_effect=ClientResponseError(
                request_info=None,
                history=(),
                status=status,
                headers={"Content-Type": "application/json", **(headers or {})},
            )
        )
    else:
        response.raise_for_status = MagicMock()
    return response


def _session(*responses: MagicMock) -> MagicMock:
    """Return a session answering each request with the next response."""
    session = MagicMock()
    session.request = AsyncMock(side_effect=list(responses))
    return session


def _auth(session: MagicMock) -> EnedisAuth:
    return EnedisAuth(session, CLIENT_ID, CLIENT_SECRET)


async def test_token_exchange_and_bearer_header() -> None:
    """Credentials are exchanged for a token sent as ``Bearer``; data is unwrapped."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"success": True, "data": [{"usage_point_id": "1"}]}),
    )
    auth = _auth(session)

    assert await auth.async_request("/pdl") == [{"usage_point_id": "1"}]

    token_call, data_call = session.request.call_args_list
    assert token_call.args == ("post", f"{URL}/accounts/token")
    assert token_call.kwargs["data"] == {
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    assert data_call.args == ("get", f"{URL}/pdl")
    assert data_call.kwargs["headers"]["Authorization"] == "Bearer jwt-1"


async def test_token_is_reused_until_expiry() -> None:
    """The token is cached, then renewed shortly before it expires."""
    data = {"success": True, "data": {}}
    with freeze_time("2026-12-12") as frozen:
        session = _session(
            _response({**TOKEN_PAYLOAD, "expires_in": 3600}),
            _response(data),
            _response(data),
            _response({**TOKEN_PAYLOAD, "access_token": "jwt-2"}),
            _response(data),
        )
        auth = _auth(session)

        await auth.async_request("/pdl")
        await auth.async_request("/pdl")
        frozen.tick(timedelta(minutes=56))
        await auth.async_request("/pdl")

    paths = [call.args[1] for call in session.request.call_args_list]
    assert paths == [f"{URL}/accounts/token", f"{URL}/pdl", f"{URL}/pdl"] * 1 + [
        f"{URL}/accounts/token",
        f"{URL}/pdl",
    ]
    assert auth.access_token == "jwt-2"


async def test_rejected_token_is_renewed_once() -> None:
    """A 401 on a data call triggers one new token exchange and a retry."""
    session = _session(
        _response(TOKEN_PAYLOAD),
        _response({"detail": "Could not validate credentials"}, status=401),
        _response({**TOKEN_PAYLOAD, "access_token": "jwt-2"}),
        _response({"success": True, "data": "ok"}),
    )
    auth = _auth(session)

    assert await auth.async_request("/pdl") == "ok"
    last = session.request.call_args_list[-1]
    assert last.kwargs["headers"]["Authorization"] == "Bearer jwt-2"


async def test_invalid_credentials() -> None:
    """Wrong client credentials raise :class:`AuthenticationError`."""
    auth = _auth(_session(_response({"detail": "Invalid client credentials"}, 401)))

    with pytest.raises(AuthenticationError, match="Invalid client credentials"):
        await auth.async_request("/pdl")


async def test_quota_refusal_in_200_body() -> None:
    """A ``success: false`` quota refusal is raised as :class:`ThrottlingError`."""
    auth = _auth(
        _session(
            _response(TOKEN_PAYLOAD),
            _response(
                {
                    "success": False,
                    "error": {
                        "code": "ENEDIS_RATE_LIMITED",
                        "message": "Quota Enedis atteint",
                        "retry_at": "2026-12-12T15:00:00Z",
                    },
                }
            ),
        )
    )

    with pytest.raises(ThrottlingError) as excinfo:
        await auth.async_request("/enedis/consumption/daily/01234567890")

    assert excinfo.value.next_access_time == "2026-12-12T15:00:00Z"
    assert isinstance(excinfo.value, LimitReached)


async def test_http_429_is_throttling() -> None:
    """An HTTP 429 is raised as :class:`ThrottlingError` with ``Retry-After``."""
    auth = _auth(
        _session(
            _response(TOKEN_PAYLOAD),
            _response({"detail": "Too many requests"}, 429, {"Retry-After": "120"}),
        )
    )

    with pytest.raises(ThrottlingError) as excinfo:
        await auth.async_request("/pdl")

    assert excinfo.value.next_access_time == "120"


async def test_other_failure_is_enedis_exception() -> None:
    """A non-quota ``success: false`` body is a plain :class:`EnedisException`."""
    auth = _auth(
        _session(
            _response(TOKEN_PAYLOAD),
            _response(
                {
                    "success": False,
                    "error": {"code": "ENEDIS_ERROR", "message": "ADAM-ERR0123"},
                }
            ),
        )
    )

    with pytest.raises(EnedisException, match="ADAM-ERR0123") as excinfo:
        await auth.async_request("/enedis/contract/01234567890")

    assert not isinstance(excinfo.value, LimitReached)


async def test_partial_data_is_returned() -> None:
    """``PARTIAL_DATA`` still carries usable data."""
    auth = _auth(
        _session(
            _response(TOKEN_PAYLOAD),
            _response(
                {
                    "success": True,
                    "data": {"meter_reading": {}},
                    "error": {"code": "PARTIAL_DATA", "message": "cached only"},
                }
            ),
        )
    )

    assert await auth.async_request("/enedis/consumption/detail/1") == {
        "meter_reading": {}
    }


async def test_client_secret_does_not_follow_a_redirection() -> None:
    """A redirected token request fails instead of sending the secret again."""
    session = _session(_response({}, 307))
    with pytest.raises(EnedisException) as error:
        await _auth(session).async_get_token()
    assert error.value.status == 307
    session.request.assert_awaited_once()
    assert session.request.await_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    ("base_url", "warned"),
    [
        ("http://gateway.example/api", True),
        ("http://localhost:8000/api", False),
        (URL, False),
    ],
)
def test_clear_text_base_url_is_reported(
    base_url: str, warned: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Sending the credentials in clear text over the network is reported."""
    EnedisAuth(MagicMock(), CLIENT_ID, CLIENT_SECRET, base_url=base_url)
    assert bool(caplog.records) is warned
