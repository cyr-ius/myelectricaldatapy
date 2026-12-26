"""Class for MyElectricalData authentication (https://www.v2.myelectricaldata.fr)."""

import asyncio
import base64
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import json
import logging
import re
import socket
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientResponseError, ClientSession

from .exceptions import (
    AuthenticationError,
    EnedisException,
    HttpRequestError,
    LimitReached,
    PayloadError,
    ThrottlingError,
    TimeoutExceededError,
)
from .formats import FORMAT_2026, FORMAT_HEADER

logger = logging.getLogger(__name__)

URL = "https://www.v2.myelectricaldata.fr/api"
TOKEN_PATH = "/accounts/token"

# Renew the access token this long before it actually expires, so a request
# never leaves with a token that expires while in flight.
TOKEN_EXPIRY_MARGIN = timedelta(minutes=5)

# Quota refusals the gateway reports in a 200 ``{"success": false}`` body
# instead of an HTTP 429: the per-account daily quota and the Enedis hourly
# quota shared by the gateway (the latter carries ``retry_at``).
QUOTA_CODES = ("RATE_LIMIT_EXCEEDED", "ENEDIS_RATE_LIMITED")

# Floor of a throttling wait, so a ``Retry-After: 0`` does not hammer the API.
MIN_RETRY_WAIT = 1.0


# Hosts reachable in clear text without leaving the machine.
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

_USAGE_POINT_ID = re.compile(r"\d{7,}(?=\d{4})")


def _masked(path: str) -> str:
    """Return ``path`` for the logs, with only the last 4 digits of a PDL."""
    return _USAGE_POINT_ID.sub("***", path)


async def _sleep(delay: float) -> None:
    """Wait ``delay`` seconds before a retry (patched in tests)."""
    await asyncio.sleep(delay)


def _jwt_expiry(token: str) -> datetime | None:
    """Return the ``exp`` claim of a JWT, without verifying its signature.

    The token endpoint does not always return ``expires_in``; the token itself
    carries its expiry.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
        return datetime.fromtimestamp(int(claims["exp"]), UTC)
    except (IndexError, KeyError, OSError, OverflowError, TypeError, ValueError):
        return None


def _token_expiry(token: str, expires_in: Any) -> datetime:
    """Return when ``token`` expires: ``expires_in``, its ``exp`` claim or 1 hour."""
    now = datetime.now(UTC)
    try:
        if (seconds := int(expires_in)) > 0:
            return now + timedelta(seconds=seconds)
    except (OverflowError, TypeError, ValueError):
        pass
    return _jwt_expiry(token) or now + timedelta(hours=1)


def _error_detail(body: Any) -> Any:
    """Return the most useful error description carried by ``body``."""
    if isinstance(body, Mapping):
        if isinstance(error := body.get("error"), Mapping):
            return error.get("message") or error.get("code") or error
        if "detail" in body:
            return body["detail"]
    return body


def _unwrap(body: Any) -> Any:
    """Return the ``data`` of an ``APIResponse`` envelope, raising on failure.

    Every v2 endpoint answers ``{"success": bool, "data": ..., "error": {...}}``.
    A refused call may still come back with HTTP 200 and ``success: false``.
    """
    if not isinstance(body, Mapping) or "success" not in body:
        return body

    error = body.get("error")
    if body["success"] is True:
        if isinstance(error, Mapping) and error.get("code"):
            # e.g. PARTIAL_DATA: the gateway hit a quota and served the cache.
            logger.warning(
                "Partial response from MyElectricalData: %s", _error_detail(body)
            )
        return body.get("data")

    if isinstance(error, Mapping) and error.get("code") in QUOTA_CODES:
        raise ThrottlingError(
            _error_detail(body), next_access_time=error.get("retry_at")
        )
    raise EnedisException(_error_detail(body))


class EnedisAuth:
    """MyElectricalData API client using the OAuth 2.0 client credentials flow."""

    def __init__(
        self,
        session: ClientSession,
        client_id: str,
        client_secret: str,
        timeout: int = 30,
        base_url: str = URL,
        *,
        max_retries: int = 0,
        max_wait: float = 60.0,
    ) -> None:
        """Init.

        ``max_retries`` automatic retries (none by default) are made on
        throttling with a known short wait, HTTP 429, server errors (5xx),
        network errors and timeouts; ``max_wait`` caps a single wait, in
        seconds: a throttling asking to wait longer is raised at once.
        """
        self.session = session
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        url = urlsplit(self.base_url)
        if url.scheme == "http" and url.hostname not in LOCAL_HOSTS:
            logger.warning(
                "The API base URL uses http: the credentials are sent in clear text"
            )
        self.access_token: str | None = None
        self.token_expires_at: datetime | None = None
        self.max_retries = max(int(max_retries), 0)
        self.max_wait = float(max_wait)
        self._token_lock = asyncio.Lock()

    @property
    def token_is_valid(self) -> bool:
        """Return True if the cached access token can still be used."""
        return (
            self.access_token is not None
            and self.token_expires_at is not None
            and datetime.now(UTC) < self.token_expires_at - TOKEN_EXPIRY_MARGIN
        )

    async def async_get_token(self, force: bool = False) -> str:
        """Return a valid access token, requesting a new one when needed."""
        async with self._token_lock:
            if not force and self.token_is_valid:
                assert self.access_token is not None
                return self.access_token

            payload = await self._async_send(
                TOKEN_PATH,
                "post",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                # A 307/308 would send the client secret again, to any host.
                allow_redirects=False,
            )
            if not isinstance(payload, Mapping) or not payload.get("access_token"):
                raise AuthenticationError(
                    "MyElectricalData did not return an access token."
                )

            self.access_token = str(payload["access_token"])
            self.token_expires_at = _token_expiry(
                self.access_token, payload.get("expires_in")
            )
            return self.access_token

    async def async_request(self, path: str, method: str = "get", **kwargs: Any) -> Any:
        """Send an authenticated request and return the payload ``data``.

        Transient failures are retried up to ``max_retries`` times.
        """
        retry = 0
        while True:
            try:
                return await self._async_request_once(path, method, **kwargs)
            except EnedisException as error:
                if (
                    retry >= self.max_retries
                    or (delay := self._retry_delay(error, retry)) is None
                ):
                    raise
                retry += 1
                logger.warning(
                    "%s on %s (%s), retry %s/%s in %.1fs",
                    type(error).__name__,
                    _masked(path),
                    error,
                    retry,
                    self.max_retries,
                    delay,
                )
                await _sleep(delay)

    def _backoff(self, retry: int) -> float:
        """Return the exponential backoff (1s, 2s, 4s...) of a retry."""
        return float(min(2.0**retry, self.max_wait))

    def _retry_delay(self, error: EnedisException, retry: int) -> float | None:
        """Return how long to wait before retrying ``error``, None to give up."""
        if isinstance(error, ThrottlingError):
            if (retry_after := error.retry_after) is not None:
                if retry_after > self.max_wait:
                    return None
                return max(retry_after, MIN_RETRY_WAIT)
            if error.status == 429:
                return self._backoff(retry)
            # e.g. the daily quota: waiting a few seconds will not help.
            return None
        if isinstance(error, (AuthenticationError, LimitReached, PayloadError)):
            return None
        if isinstance(error, (HttpRequestError, TimeoutExceededError)):
            return self._backoff(retry)
        if error.status is not None and error.status >= 500:
            return self._backoff(retry)
        return None

    async def _async_request_once(self, path: str, method: str, **kwargs: Any) -> Any:
        """Send an authenticated request, renewing a rejected token once."""
        for attempt in range(2):
            token = await self.async_get_token(force=attempt > 0)
            headers = dict(kwargs.get("headers") or {})
            headers.update(
                {
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                    # Enedis Data Connect 2026 payloads; without this header the
                    # gateway serves the deprecated v5 format.
                    FORMAT_HEADER: FORMAT_2026,
                }
            )
            try:
                body = await self._async_send(
                    path, method, **{**kwargs, "headers": headers}
                )
            except AuthenticationError:
                # The token was revoked or the secret regenerated: get a new
                # token once, then give up.
                self.access_token = None
                if attempt:
                    raise
                continue
            return _unwrap(body)
        raise AuthenticationError("Authentication failed.")  # pragma: no cover

    async def _async_send(self, path: str, method: str, **kwargs: Any) -> Any:
        """Send a request and decode the JSON answer, mapping errors."""
        contents = b""
        try:
            async with asyncio.timeout(self.timeout):
                logger.debug(
                    "Request: %s (%s) - %s",
                    _masked(path),
                    method,
                    kwargs.get("params"),
                )
                response = await self.session.request(
                    method, f"{self.base_url}{path}", **kwargs
                )
                contents = await response.read()
                response.raise_for_status()
                if not kwargs.get("allow_redirects", True) and response.status >= 300:
                    raise EnedisException(
                        "Unexpected redirection from MyElectricalData, "
                        "check the API base URL.",
                        status=response.status,
                    )
        except TimeoutError as error:
            raise TimeoutExceededError(
                "Timeout occurred while connecting to MyElectricalData."
            ) from error
        except ClientResponseError as error:
            message = contents.decode("utf8", errors="replace")
            try:
                body: Any = json.loads(message)
            except json.JSONDecodeError:
                body = {"message": message}
            detail = _error_detail(body)
            if error.status in (401, 403):
                raise AuthenticationError(detail, status=error.status) from error
            if error.status == 429:
                headers: Mapping[str, str] = error.headers or {}
                raise ThrottlingError(
                    detail,
                    next_access_time=headers.get("Retry-After"),
                    status=error.status,
                ) from error
            if error.status == 409:
                raise LimitReached(detail, status=error.status) from error
            raise EnedisException(detail, status=error.status) from error
        except (ClientError, socket.gaierror) as error:
            raise HttpRequestError(
                "Error occurred while communicating with MyElectricalData."
            ) from error

        if "application/json" not in response.headers.get("Content-Type", ""):
            return await response.text()

        try:
            return await response.json()
        except (ClientError, ValueError) as error:
            raise PayloadError(
                "Malformed JSON response from MyElectricalData."
            ) from error
